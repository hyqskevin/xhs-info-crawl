"""opencli Browser Bridge 扩展自动发现。

spec: docs/superpowers/specs/2026-09-02-extension-autodiscovery-bind-flow-design.md

优先级：
1. 显式配置 settings.opencli_extension_dir（用户配置最高优先）
2. 缓存命中 settings.data_dir / "opencli-extension" / <version>/（随 DATA_DIR 切换）
3. 从 chrome-pool 任一已装实例的 Default/Extensions 提取 → copytree 到缓存目录
4. 找不到返回 None（ChromePool 保持 headless 兼容行为）

另提供 CDP 探测辅助（extension-status 端点使用，测试可 monkeypatch）。
"""
from __future__ import annotations

import logging
import shutil
import urllib.request
from pathlib import Path

from app.core.config import Settings

logger = logging.getLogger(__name__)

# opencli Browser Bridge 扩展 ID（Chrome Web Store / 未打包安装通用）
BROWSER_BRIDGE_EXTENSION_ID = "ildkmabpimmkaediidaifkhjpohdnifk"


def _has_manifest(path: Path) -> bool:
    return (path / "manifest.json").is_file()


def _latest_version_dir(base: Path) -> Path | None:
    """base 下含 manifest.json 的版本子目录中取名字序最大的一个。"""
    if not base.is_dir():
        return None
    candidates = sorted(
        (d for d in base.iterdir() if d.is_dir() and _has_manifest(d)),
        key=lambda d: d.name,
    )
    return candidates[-1] if candidates else None


def _extract_to_cache(source: Path, cache_root: Path) -> Path:
    """把已安装扩展 copytree 到缓存目录 <EXT_ID>-<version>/，返回缓存路径。"""
    cache_root.mkdir(parents=True, exist_ok=True)
    target = cache_root / f"{BROWSER_BRIDGE_EXTENSION_ID}-{source.name}"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    logger.info("已从 %s 提取 opencli 扩展到缓存 %s", source, target)
    return target


def resolve_extension_dir(settings: Settings) -> Path | None:
    """解析 opencli Browser Bridge 扩展目录；找不到返回 None。"""
    explicit = settings.opencli_extension_dir
    if explicit is not None:
        return explicit

    cache_root = settings.data_dir / "opencli-extension"
    cached = _latest_version_dir(cache_root)
    if cached is not None:
        return cached

    # 从 chrome-pool 任一已装实例提取（用户曾手动装过一次即可）
    # 2026-11-07：扫多个候选根目录 —— 项目根 .env 与 backend/.env 的
    # CHROME_USER_DATA_DIR 指向不同位置（相对路径 vs 绝对路径），
    # 只扫 resolve_project_path() 那一个会漏掉真实在用的实例目录 → 扩展提取不到
    # → resolve 返回 None → 实例以 --headless=new 无扩展启动 → opencli 无法驱动。
    for pool_root in _pool_root_candidates(settings):
        if not pool_root.is_dir():
            continue
        for installed in sorted(pool_root.glob(f"*/Default/Extensions/{BROWSER_BRIDGE_EXTENSION_ID}/*")):
            if _has_manifest(installed):
                return _extract_to_cache(installed, cache_root)
    return None


def _pool_root_candidates(settings: Settings) -> list[Path]:
    """chrome-pool 实例目录的全部候选位置（去重，保持优先级）。

    2026-11-07：实例实际跑在 settings.data_dir/chrome-pool（.env 绝对路径），
    而 settings.chrome_user_data_dir 可能是相对路径（解析到项目内另一处）。
    两处都要扫，否则会漏。
    """
    candidates: list[Path] = []

    def _add(p: Path | None) -> None:
        if p is not None and p not in candidates:
            candidates.append(p)

    # 1) .env 里声明的（可能是相对路径 → 解析到项目内）
    try:
        _add(settings.resolve_project_path(settings.chrome_user_data_dir))
    except Exception:
        pass
    # 2) 运行数据目录下的（.env 绝对路径时就是这里 = 实例真实位置）
    try:
        _add(settings.data_dir / "chrome-pool")
    except Exception:
        pass
    return candidates


# ── CDP 探测辅助（extension-status 端点用）──────────────────────────────────


def _cdp_get_json(port: int, path: str, timeout: float = 2.0) -> list | dict | None:
    import json

    url = f"http://127.0.0.1:{port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - 探测失败一律视为不可用
        return None


def cdp_version_ok(port: int, timeout: float = 2.0) -> bool:
    """CDP /json/version 可达即 Chrome 实例运行中。"""
    return _cdp_get_json(port, "/json/version", timeout) is not None


def cdp_has_extension(port: int, timeout: float = 2.0, extension_id: str = BROWSER_BRIDGE_EXTENSION_ID) -> bool:
    """/json/list 存在该扩展的 chrome-extension:// 条目即已加载。"""
    targets = _cdp_get_json(port, "/json/list", timeout)
    if not isinstance(targets, list):
        return False
    prefix = f"chrome-extension://{extension_id}/"
    return any(str(t.get("url", "")).startswith(prefix) for t in targets if isinstance(t, dict))


def cdp_load_unpacked_extension(port: int, extension_dir: str | Path, timeout: float = 10.0) -> bool:
    """通过 CDP Extensions.loadUnpacked 把扩展装进运行中的 Chrome（2026-11-27）。

    背景：Chrome 137+ 正式版禁用 --load-extension 命令行加载未打包扩展；
    仅复制文件到 Default/Extensions/ 也不会被加载（Secure Preferences 需完整注册）。
    CDP Extensions.loadUnpacked 是官方通道：加载 + 写完整 Secure Preferences 注册
    （path 指向源目录），重启 Chrome 后仍自动加载（持久化）。
    实测：Chrome 158 + 项目两个账号实例均一次成功。

    返回 True = 扩展已加载并注册；任何异常/失败返回 False（调用方决定重建或告警）。
    """
    ver = _cdp_get_json(port, "/json/version", timeout=2.0)
    if not isinstance(ver, dict):
        return False
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        return False
    try:
        import json
        import websocket  # websocket-client（项目既有依赖）

        ws = websocket.create_connection(ws_url, timeout=timeout)
        try:
            ws.send(json.dumps({
                "id": 1,
                "method": "Extensions.loadUnpacked",
                "params": {"path": str(extension_dir)},
            }))
            resp = json.loads(ws.recv())
        finally:
            ws.close()
    except Exception as exc:  # noqa: BLE001 - 装扩展失败不阻断实例使用
        logger.warning("CDP Extensions.loadUnpacked 失败（port=%s）：%s", port, exc)
        return False
    ext_id = (resp.get("result") or {}).get("id")
    if ext_id == BROWSER_BRIDGE_EXTENSION_ID:
        logger.info("Browser Bridge 扩展已通过 CDP 装入 port=%s", port)
        return True
    logger.warning("CDP loadUnpacked 返回异常（port=%s）：%s", port, str(resp)[:200])
    return False


def wait_browser_session_ready(
    settings: Settings,
    session_name: str,
    timeout_s: float = 15.0,
    *,
    cdp_endpoint: str | None = None,
    profile_alias: str | None = None,
) -> bool:
    """轮询 ``browser <session> state`` 直到扩展响应（Chrome 新启动后有时序延迟）。

    ChromePool.acquire 启动 Chrome 后，Browser Bridge 扩展需几秒才连上 opencli daemon，
    此间所有 browser 命令都会 OpenCLITimeout。调用方（扫码登录/打开登录页）应先等就绪。

    返回 True=就绪；False=超时仍无响应（调用方返回 503 提示用户稍后重试）。

    cdp_endpoint / profile_alias 必须透传给 OpenCLIAdapter：不透传时探测落在默认 Chrome
    （永远在线）→ 假阳性就绪 → 静默改道默认 profile。spec 2026-09-12-auto-profile-binding §3。
    """
    import time

    from app.services.crawler import OpenCLIError, OpenCLITimeout
    from app.services.opencli_adapter import OpenCLIAdapter

    adapter = OpenCLIAdapter(
        settings,
        session=session_name,
        cdp_endpoint=cdp_endpoint,
        # 仅在无 cdp_endpoint 时透传 profile_alias；双传会同时注入 --profile 与 CDP env，
        # 触发 spec 2026-09-12-auto-profile-binding §3 要封死的静默改道路径。
        profile_alias=None if cdp_endpoint else profile_alias,
    )
    deadline = time.monotonic() + max(timeout_s, 0)
    while True:
        try:
            # opencli v2：browser 子命令用 --session 选项（位置参数形式已失效）
            browser_args = getattr(adapter, "_browser_args", None)
            args = (
                browser_args("state")
                if callable(browser_args)
                else ["browser", session_name, "state"]
            )
            adapter.run(args, timeout=3)
            return True
        except OpenCLITimeout:
            pass
        except OpenCLIError:
            pass
        except Exception as exc:  # pragma: no cover - 兜底
            logger.warning("wait_browser_session_ready %s unexpected error: %s", session_name, exc)
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)
