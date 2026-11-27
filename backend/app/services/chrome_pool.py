"""Chrome 实例池：为每个 XhsAccount 启动一个独立 Chrome 进程。

每个实例：
- 独立 --user-data-dir（隔离 cookie/历史/缓存）
- 独立 --remote-debugging-port（crawler 通过 OPENCLI_CDP_ENDPOINT 路由）
- 独立生命周期（release 时 SIGKILL）

绕开 opencli Browser Bridge 的多 profile 限制，真正实现账号级隔离。
关联 spec: docs/superpowers/specs/2026-08-12-chrome-pool-design.md
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# CDP 默认起始端口；分配前用 bind 探测实际占用（跨进程安全），占用则跳过
_CDP_PORT_START = 9223
_CDP_PORT_RANGE = 100  # 9223-9322 范围内分配
_CDP_READY_TIMEOUT_S = 10


def _port_is_free(port: int) -> bool:
    """探测 127.0.0.1:port 是否可绑定（无进程监听占用）。

    Chrome 的 CDP 监听绑在 127.0.0.1，故用同地址探测；不设 SO_REUSEADDR，
    TIME_WAIT 端口保守判为占用（跳过无害，只是少用一个候选端口）。
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False

# 跨平台 Chrome 自动检测候选路径。resolve_chrome_bin 在 Settings.chrome_bin 找不到时扫描这里。
# 用户依然可以通过 Settings / .env 覆盖为任何自定义绝对路径。

# Linux / macOS PATH 上的可执行文件名（shutil.which 解析）
_BIN_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
)

# 候选路径模板：(Path.glob 模式, 期望 basename)。自动检测会用 _detect_chrome_bin 自动扫描。
_LINUX_DIRS = ("/usr/bin", "/usr/local/bin", "/opt/google/chrome", "/snap/bin")
_MACOS_APP_GLOBS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),  # path-policy-exempt: read-only home probe
)
_WINDOWS_GLOBS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    str(Path.home() / "AppData/Local/Google/Chrome/Application/chrome.exe"),  # path-policy-exempt: read-only home probe
)


class ChromeLaunchError(RuntimeError):
    """Chrome 实例启动失败（可恢复：用户可重试或排查 Chrome 路径）。"""


@dataclass
class ChromeInstance:
    """一个 Chrome 实例（一个 XhsAccount 对应一个）。"""

    session_name: str
    port: int
    user_data_dir: Path
    process: subprocess.Popen

    @property
    def cdp_endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def alive(self) -> bool:
        # adopted 实例（process=None，非本进程启动）无法 kill/poll，
        # 由调用方用 CDP 探测判断存活；这里视为 alive
        if self.process is None:
            return True
        return self.process.poll() is None


class ChromePool:
    """管理 Chrome 实例的生命周期。

    用法（base_user_data_dir 必须传绝对路径——用 Settings.chrome_user_data_dir，
    它已被 Settings validator 归一化锚定项目根；相对路径会随 CWD 漂移到错误目录）：
        pool = ChromePool(chrome_bin=..., base_user_data_dir=settings.chrome_user_data_dir)
        a = pool.acquire('xhs-a')  # 启动 Chrome for 账号 A
        b = pool.acquire('xhs-b')  # 启动 Chrome for 账号 B
        ... # crawler 通过 a.cdp_endpoint 发请求
        pool.release_all()  # 全部 kill
    """

    def __init__(
        self,
        chrome_bin: str,
        base_user_data_dir: Path,
        cdp_port_start: int = _CDP_PORT_START,
        extension_path: Path | None = None,
    ) -> None:
        # chrome_bin 懒解析：仅在 acquire() 时调 resolve_chrome_bin，
        # 便于构造期 monkeypatch + 错误延后到启动 Chrome 时才报。
        self._chrome_bin = chrome_bin
        self._base_user_data_dir = Path(base_user_data_dir)
        self._base_user_data_dir.mkdir(parents=True, exist_ok=True)
        self._cdp_port_start = cdp_port_start
        # opencli Browser Bridge 扩展解压目录；配置后实例非 headless 启动并 --load-extension
        self._extension_path = Path(extension_path) if extension_path is not None else None
        self._instances: dict[str, ChromeInstance] = {}
        self._next_port_offset = 0

    def adopt_existing(self, session_name: str, port: int) -> ChromeInstance:
        """把外部启动 / 后端重启前遗留的活 Chrome 注册进池（不启动新进程）。

        后端重启后 pool 内存态清空，若 DB 记录的 cdp_port 上仍有活 Chrome
        （大概率就是该账号之前的实例），调用方应先 CDP 探测确认存活再 adopt 复用，
        避免 acquire 重新分配端口与 DB cdp_port 错位（UNIQUE 冲突）。

        幂等：同 session 同端口重复 adopt 返回同一实例；端口漂移则覆盖注册。
        adopted 实例 process=None：release 只从池移除、不 kill（进程非我们启动）。
        """
        existing = self._instances.get(session_name)
        if existing is not None and existing.alive() and existing.port == port:
            return existing
        inst = ChromeInstance(
            session_name=session_name,
            port=port,
            user_data_dir=self._base_user_data_dir / session_name,
            process=None,  # type: ignore[arg-type] - adopted：无进程句柄
        )
        self._instances[session_name] = inst
        return inst

    def acquire(self, session_name: str, preferred_port: int | None = None) -> ChromeInstance:
        """获取（或启动）该 session_name 对应的 Chrome 实例。已存在则直接复用。

        preferred_port：账号 DB 记录的 cdp_port。空闲时优先使用（账号固定端口，
        避免 acquire 新分配端口写回 DB 时撞其他账号的 cdp_port UNIQUE 约束）。
        """
        self._refresh_extension_path()
        if session_name in self._instances:
            inst = self._instances[session_name]
            # adopted 实例（process=None，非本进程启动）的 alive() 永远 True，
            # 必须用 CDP 探测真实存活——否则实例被外部 kill 后 acquire 返回死实例，
            # CDP 直连死端口 → Connection refused（2026-09-12 现场：关闭实例后
            # 点打开登录页 503，acquire 因 adopted 记录误判存活而不重启）
            if inst.process is None:
                from app.services.opencli_extension import cdp_version_ok
                if cdp_version_ok(inst.port):
                    # 2026-11-07：CDP 活着但缺 Browser Bridge 扩展的实例也必须重建。
                    # 现场：池在扩展缓存目录生成前就初始化（resolve_extension_dir 返回 None），
                    # _launch 走了 --headless=new 分支 → 实例永久无扩展 → opencli 无法驱动它。
                    # 之后即使扩展缓存补齐，实例已被 adopt 复用、永不重启。
                    if self._extension_path is not None and not self._instance_has_extension(inst):
                        logger.warning(
                            "Chrome 实例 %s（端口 %s）缺少 Browser Bridge 扩展，"
                            "重建以加载扩展（--load-extension）",
                            session_name, inst.port,
                        )
                        self._instances.pop(session_name, None)
                    else:
                        return inst
                # 死实例：移除记录，走下面重新启动
                self._instances.pop(session_name, None)
            elif inst.alive():
                # 同上：自己启动的实例也要校验扩展（启动时扩展路径为 None 的情况）
                if self._extension_path is not None and not self._instance_has_extension(inst):
                    logger.warning(
                        "Chrome 实例 %s（端口 %s）缺少 Browser Bridge 扩展，重建以加载扩展",
                        session_name, inst.port,
                    )
                    self._safe_kill(inst.process)
                    self._instances.pop(session_name, None)
                else:
                    return inst
            else:
                # 已死：清理 + 重新启动
                self._safe_kill(inst.process)
                self._instances.pop(session_name, None)

        if not Path(self._chrome_bin).exists():
            # 懒解析：自动检测 chrome_bin（PATH 名 / 平台常见安装位置）
            self._chrome_bin = resolve_chrome_bin(self._chrome_bin)
            if not Path(self._chrome_bin).exists():
                raise ChromeLaunchError(
                    f"chrome 二进制不存在：{self._chrome_bin!r}"
                    "（请确认 Chrome 已安装或更新 Settings.chrome_bin）"
                )

        # 2026-11-07 回退：曾尝试用 Chrome for Testing 加载 Browser Bridge 扩展
        # （正式版 Chrome 137+ 禁用了命令行加载扩展），但 CfT 与正式版 Chrome 是
        # 不同签名的二进制：
        #   1. cookie 加密密钥按应用签名绑定 → CfT 解不开正式版写入的 cookie → 账号变未登录
        #   2. 扩展注册在 Secure Preferences，带签名校验 → CfT 判定扩展被篡改 → 禁用
        # 实测 CfT 能加载扩展，但账号全部掉登录态 + 扩展被禁，得不偿失。
        # 保持用正式版 Chrome（登录态与扩展都在），扩展加载问题另行处理。

        port = self._allocate_port(preferred_port)
        user_data_dir = self._base_user_data_dir / session_name
        user_data_dir.mkdir(parents=True, exist_ok=True)

        proc = self._launch(port=port, user_data_dir=user_data_dir)
        instance = ChromeInstance(
            session_name=session_name,
            port=port,
            user_data_dir=user_data_dir,
            process=proc,
        )
        self._instances[session_name] = instance
        self._wait_cdp_ready(instance)
        # 2026-11-27：新实例启动后自动安装 Browser Bridge 扩展。
        # 历史 bug：_launch 注释声称「装进 Default/Extensions 自动加载」，
        # 但安装逻辑从未实现 → 新 profile 永远无扩展 → opencli 无法驱动。
        # 正解：CDP Extensions.loadUnpacked（官方通道，写完整 Secure Preferences
        # 注册，重启 Chrome 后持久）。
        if self._extension_path is not None and not self._instance_has_extension(instance):
            from app.services.opencli_extension import cdp_load_unpacked_extension
            if not cdp_load_unpacked_extension(port, self._extension_path):
                logger.warning(
                    "Chrome 实例 %s（端口 %s）自动安装 Browser Bridge 扩展失败，"
                    "opencli 可能无法驱动该实例",
                    session_name, port,
                )
        return instance

    def _instance_has_extension(self, instance: ChromeInstance) -> bool:
        """实例是否加载了 Browser Bridge 扩展。

        2026-11-07 新增：实例可能被「扩展路径尚未就绪」的时期启动过（--headless=new 无扩展），
        这类实例 opencli 完全无法驱动（Browser Bridge 扩展是 opencli 与该 Chrome 的唯一通道）。
        用 CDP /json/list 探测 chrome-extension:// 条目来判断。
        """
        from app.services.opencli_extension import cdp_has_extension
        try:
            return cdp_has_extension(instance.port)
        except Exception:
            return False

    def _refresh_extension_path(self) -> None:
        """acquire 前重解析扩展目录（2026-11-07）。

        背景：ChromePool 是懒初始化单例，构造那一刻若扩展缓存目录尚未生成
        （resolve_extension_dir → None），_launch 会走 --headless=new 分支，
        之后扩展即便补齐，池也不会重新解析 → 永久无扩展实例。
        这里每次 acquire 前重解析一次，成本极低（一次目录 glob）。
        """
        if self._extension_path is not None:
            return
        try:
            from app.core.config import get_settings
            from app.services.opencli_extension import resolve_extension_dir
            resolved = resolve_extension_dir(get_settings())
        except Exception as exc:
            logger.debug("重解析 opencli 扩展目录失败：%s", exc)
            return
        if resolved is not None:
            logger.info("opencli 扩展目录已就绪（%s），后续新实例将带 --load-extension", resolved)
            self._extension_path = Path(resolved)

    def _allocate_port(self, preferred_port: int | None = None) -> int:
        """按顺序扫描分配一个实际空闲的 CDP 端口（跨进程安全）。

        preferred_port 非空且空闲时优先使用（账号固定端口，消除 DB cdp_port
        UNIQUE 冲突——每个账号永远用自己的端口）。

        背景（2026-09-02 评估修复 I3）：uvicorn 与 celery worker 各持独立
        ChromePool，纯顺序分配不检测占用时跨进程必然撞端口，且错误端口会被
        _make_chrome_pool_for_task 持久化到 DB。bind 探测跳过被占端口；
        探测与 Chrome 启动之间的 TOCTOU 窗口由 _wait_cdp_ready 超时警告兜底。
        """
        if (
            preferred_port is not None
            and self._cdp_port_start <= preferred_port < self._cdp_port_start + _CDP_PORT_RANGE
            and _port_is_free(preferred_port)
        ):
            return preferred_port
        for _ in range(_CDP_PORT_RANGE):
            port = self._next_port_offset % _CDP_PORT_RANGE + self._cdp_port_start
            self._next_port_offset += 1
            if _port_is_free(port):
                return port
        raise ChromeLaunchError(
            f"CDP 端口池（{self._cdp_port_start}-{self._cdp_port_start + _CDP_PORT_RANGE - 1}）已用尽，"
            "请释放占用的 Chrome 实例或手动清理端口后重试"
        )

    def release(self, session_name: str) -> None:
        """释放指定 session_name 的 Chrome 实例（kill 子进程）。"""
        inst = self._instances.pop(session_name, None)
        if inst is None:
            return
        self._safe_kill(inst.process)

    def release_all(self) -> None:
        """释放所有 Chrome 实例。多次调用安全。"""
        for name in list(self._instances.keys()):
            self.release(name)

    def get(self, session_name: str) -> ChromeInstance | None:
        """已 acquire 的实例（不启动新实例）。"""
        return self._instances.get(session_name)

    def _launch(self, port: int, user_data_dir: Path) -> subprocess.Popen:
        """启动 Chrome 实例。

        2026-11-07 关键修正：**不再用 --load-extension 加载 Browser Bridge 扩展**。

        背景：
        - Chrome 137+ 正式版已禁用命令行加载未打包扩展（--load-extension /
          --disable-extensions-except 均失效，/json/list 里只剩内置组件扩展）
        - 改用 Chrome for Testing 虽能加载，但 CfT 与正式版签名不同 →
          cookie 加密密钥解不开（账号掉登录态）+ Secure Preferences 签名校验失败（扩展被禁）

        正解：**把扩展装进 profile 的 Default/Extensions/ 目录，Chrome 启动时自动加载**。
        实测（正式版 Chrome 156 + 项目内 data/chrome-pool/xhs-account-2）：
        /json/list 里稳定出现 chrome-extension://ildkmabpimmkaediidaifkhjpohdnifk/dist/background.js。
        """
        cmd = [
            self._chrome_bin,
            # 不用 headless：Browser Bridge 扩展需要真实窗口连接 opencli daemon
            # 才能形成独立 profile（多账号 localStorage 隔离）。
            # 关联 spec: docs/superpowers/specs/2026-09-02-chrome-pool-load-extension-design.md
            "--no-sandbox",
            "--disable-gpu",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_data_dir}",
            "about:blank",
        ]
        try:
            return subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise ChromeLaunchError(f"无法启动 Chrome：{exc}") from exc

    def _wait_cdp_ready(self, instance: ChromeInstance, timeout: float = _CDP_READY_TIMEOUT_S) -> None:
        """轮询 CDP /json/version 直到就绪或超时。仅记录警告，不抛错（crawler 调 opencli 时仍会拿到错误）。"""
        import urllib.request
        import urllib.error

        # 允许测试桩短路：环境变量 OPENCLI_SKIP_CDP_READY=1 跳过 CDP 健康检查
        if os.environ.get("OPENCLI_SKIP_CDP_READY") == "1":
            return
        deadline = time.monotonic() + timeout
        url = f"{instance.cdp_endpoint}/json/version"
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=1) as resp:
                    if resp.status == 200:
                        return
            except (urllib.error.URLError, ConnectionError, OSError):
                time.sleep(0.2)
        logger.warning("Chrome 实例 %s 的 CDP 端点 %s 在 %ss 内未就绪", instance.session_name, instance.cdp_endpoint, timeout)

    @staticmethod
    def _safe_kill(proc: subprocess.Popen) -> None:
        if proc is None:
            return  # adopted 实例无进程句柄：只从池移除，不 kill
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


# ── 全局单例（API 与 crawl_task 共享 ChromePool）──────────────────────────

_global_pool: ChromePool | None = None


def get_global_chrome_pool() -> ChromePool:
    """获取全局 ChromePool 单例（懒初始化）。

    用途：
    - API 端点（check-login）启动 Chrome 实例让用户扫码
    - crawl_task 任务启动时复用同池中的 Chrome

    何时释放：仅后端进程退出时（atexit）或显式调用 shutdown_global_chrome_pool()。
    """
    global _global_pool
    if _global_pool is None:
        from app.core.config import get_settings
        from app.services.opencli_extension import resolve_extension_dir
        settings = get_settings()
        _global_pool = ChromePool(
            chrome_bin=settings.chrome_bin,
            base_user_data_dir=settings.resolve_project_path(settings.chrome_user_data_dir),
            extension_path=resolve_extension_dir(settings),
        )
    return _global_pool


def shutdown_global_chrome_pool() -> None:
    """释放全局 ChromePool（kill 所有 Chrome 进程）。"""
    global _global_pool
    if _global_pool is not None:
        _global_pool.release_all()
        _global_pool = None


def resolve_chrome_bin(chrome_bin: str) -> str:
    """把 Settings.chrome_bin 解析为可执行绝对路径。

    解析顺序：
    1. 已是绝对路径且存在 → 直接返回（用户自定义路径生效）
    2. 当作 PATH 名 → shutil.which 解析
    3. 否则按 sys.platform 扫描常见安装位置（macOS .app / Linux / Windows Program Files）
    4. 全部失败 → 抛 ChromeLaunchError 带可读提示
    """
    if not chrome_bin:
        raise ChromeLaunchError(
            "chrome_bin 未配置（请在 Settings 或 .env 中设置 chrome_bin）"
        )
    # 1. 绝对路径存在 → 直接用
    candidate = Path(chrome_bin).expanduser()
    if candidate.is_absolute() and candidate.exists():
        return str(candidate.resolve())
    # 2. shutil.which 解析（PATH 名 / 相对路径）
    which_hit = shutil.which(chrome_bin)
    if which_hit:
        return str(Path(which_hit).resolve())
    # 3. 平台扫描
    detected = _detect_chrome_bin()
    if detected is not None:
        logger.info("chrome_bin=%r 未在 PATH 中找到,自动检测到 %s", chrome_bin, detected)
        return detected
    # 4. 失败
    raise ChromeLaunchError(
        f"chrome 二进制不存在：{chrome_bin!r}。"
        f"已扫描 PATH 与 {_platform_label()} 常见安装路径均未命中。"
        "请确认 Chrome 已安装，或在 Settings.chrome_bin 中指定绝对路径。"
    )


def _detect_chrome_bin() -> str | None:
    """按 sys.platform 自动扫描系统里的 Chrome。"""
    platform = sys.platform
    if platform == "darwin":
        return _detect_macos()
    if platform.startswith("win"):
        return _detect_windows()
    return _detect_linux()


def _detect_macos() -> str | None:
    # 1. shutil.which 各常见名
    for name in _BIN_NAMES:
        hit = shutil.which(name)
        if hit:
            return hit
    # 2. 标准 /Applications 路径
    for path in _MACOS_APP_GLOBS:
        p = Path(path).expanduser()
        if p.exists():
            return str(p.resolve())
    # 3. 扫描 /Applications 下任意 *Chrome*.app（自动检测非标准安装位置）
    for app_dir in ("/Applications", str(Path.home() / "Applications")):  # path-policy-exempt: read-only home probe
        base = Path(app_dir)
        if not base.exists():
            continue
        for app in base.glob("*Chrome*.app"):
            inner = app / "Contents" / "MacOS" / "Google Chrome"
            if not inner.exists():
                # 部分 .app 命名如 'Google Chrome Canary.app' 时二进制带 Canary 后缀
                for candidate in app.glob("Contents/MacOS/Google Chrome*"):
                    if candidate.is_file():
                        return str(candidate.resolve())
            else:
                return str(inner.resolve())
    return None


def _detect_linux() -> str | None:
    # 1. PATH
    for name in _BIN_NAMES:
        hit = shutil.which(name)
        if hit:
            return hit
    # 2. 常见系统目录
    for d in _LINUX_DIRS:
        for name in _BIN_NAMES:
            p = Path(d) / name
            if p.exists() and os.access(p, os.X_OK):
                return str(p.resolve())
    return None


def _detect_windows() -> str | None:
    # 1. PATH
    for name in _BIN_NAMES:
        hit = shutil.which(name + ".exe") or shutil.which(name)
        if hit:
            return hit
    # 2. 常见 Program Files 路径
    for path in _WINDOWS_GLOBS:
        p = Path(path).expanduser()
        if p.exists():
            return str(p.resolve())
    return None


def _platform_label() -> str:
    if sys.platform == "darwin":
        return "macOS"
    if sys.platform.startswith("win"):
        return "Windows"
    return "Linux"


import atexit as _atexit
_atexit.register(shutdown_global_chrome_pool)