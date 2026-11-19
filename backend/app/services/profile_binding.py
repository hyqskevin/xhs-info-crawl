"""opencli profile 自动发现回填（全自动建档）。

账号 Chrome 实例（ChromePool 池实例，带 Browser Bridge 扩展）首次连上 daemon 时，
自动把 daemon 注册的未命名 contextId `opencli profile rename` 成账号 session_name 别名，
并回填 `xhs_accounts.profile`。

spec: docs/superpowers/specs/2026-09-12-auto-profile-binding-design.md
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass

from app.core.config import Settings

logger = logging.getLogger(__name__)


def opencli_default_profile() -> str | None:
    """读取 opencli 的**默认** profile（contextId）。

    opencli v2 把默认 profile 存在 ``~/.opencli/browser-profiles.json`` 的
    ``defaultContextId`` 字段 —— 它是 daemon 自身的「默认连接」（通常是用户日常
    那个 Chrome），**不是**任何账号专属。

    任何账号都不应绑到它：绑上去会 ① 串号 ② opencli 在 CDP 不可达时**静默回退**
    到默认 profile → 用户看到「任务把我的日常 Chrome 打开了」（2026-11-10 实测）。

    任何异常（文件缺失 / 坏 JSON / 权限）一律返回 ``None``（降级：不拦截流程）。
    """
    try:
        cfg_path = os.path.join(os.path.expanduser("~"), ".opencli", "browser-profiles.json")
        if not os.path.isfile(cfg_path):
            return None
        with open(cfg_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data.get("defaultContextId") or None
    except Exception as exc:  # pragma: no cover - 防御：文件缺失/坏 JSON 不阻断
        logger.warning("opencli_default_profile read failed: %s", exc)
    return None

# opencli profile list 行格式（v1.8.5）：
#   "  jjm94buu default — connected v1.0.24"      → ctx=jjm94buu, alias=default
#   "  dapsmxcw xhs-account-1 — connected v1.0.24" → ctx=dapsmxcw, alias=xhs-account-1
#   "  ab12cd34 — connected v1.0.24"              → ctx=ab12cd34, alias=None（未命名）
#   "  u42bcdq6 xhs-account-2 — not connected"     → connected=False
_PROFILE_LINE_RE = re.compile(
    r"^\s*([0-9a-z]{8})\s+(?:(\S+)\s+)?—\s+(connected|not connected)",
    re.MULTILINE,
)


def _iter_profile_dicts(output: str):
    """从 opencli 输出提取 profile dict 列表（v1 文本行 / v2 JSON 双格式兼容）。

    2026-11-10 修复：opencli v2 的 ``profile list`` 输出 JSON 信封
    ``{"ok":true,"data":{"profiles":[{contextId, alias, connected, ...}]}}``，
    原 v1 文本正则匹配不到 → parse_profile_list 恒返回空 →
    自动绑定（ensure_profile_binding）与 profile_connected 检测全部失效
    （配置中心「profile 未识别」的根因）。
    """
    if not output:
        return
    stripped = output.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            data = payload.get("data") or {}
            items = data.get("profiles") or []
            for item in items:
                if isinstance(item, dict) and item.get("contextId"):
                    yield item
            return
    # v1 文本行
    for m in _PROFILE_LINE_RE.finditer(stripped):
        yield {
            "contextId": m.group(1),
            "alias": m.group(2),
            "connected": m.group(3) == "connected",
        }


@dataclass
class OpencliProfile:
    context_id: str
    alias: str | None
    connected: bool
    default: bool = False


def parse_profile_list(output: str) -> list[OpencliProfile]:
    """容错解析 `opencli profile list`（v1 文本行 / v2 JSON 双格式）。"""
    profiles = []
    for item in _iter_profile_dicts(output):
        alias = item.get("alias")
        profiles.append(OpencliProfile(
            context_id=str(item.get("contextId") or ""),
            alias=(str(alias) if alias else None),
            connected=bool(item.get("connected")),
            default=bool(item.get("default")),
        ))
    return profiles


def resolve_profile_by_session(profiles: list[OpencliProfile], session_name: str) -> str | None:
    """按 ``alias == session_name`` 从已解析 profile 列表里解析该账号应绑定的 profile（contextId）。

    2026-11-10 新增（修复配置中心「profile 没自动识别」）；同日**大幅收紧**：

    opencli v2 的 ``profile list`` 里每个 profile 自带 ``alias`` 字段，open-login 启动时
    会把 profile ``rename`` 成 ``session_name``。曾据此认为「alias == session_name 的
    connected profile 就是该账号的 profile」，并用它**无条件覆盖** DB 里已有的绑定。

    ⚠️ 这个假设被证伪（2026-11-10 实测）：``~/.opencli/browser-profiles.json`` 里的 alias
    是**历史/手工写入**的映射，可能与实际运行的 Chrome 实例脱节 —— 实测注册表里
    ``dapsmxcw`` 顶着 ``xhs-account-2`` 的别名，但它实际连的是 ``xhs-account-1`` 的实例
    → 「自动纠正」把两个账号的 profile **绑反**。

    因此现在的定位：
    - **权威来源**是 Chrome 实例里扩展登记的真实 contextId
      （``chrome.storage.local`` 的 ``opencli_context_id_v1``），
      见 ``app.services.profile_probe.read_live_context_id``；
    - 本函数（alias 解析）**降级为兜底**：只在「读不到实时 contextId」时使用，
      且**只用于填充空绑定**，不再覆盖已有绑定。

    ⚠️ 无论 alias 解析还是实时读取，都**不能**用来判断「是否 connected」——
       connected 的判据是 opencli profile list 里该 contextId 的 connected 字段。
    """
    for p in profiles:
        if p.connected and p.alias == session_name:
            return p.context_id
    return None


def list_opencli_profiles(settings: Settings) -> str:
    """调 `opencli profile list`，返回原始 stdout。"""
    bin_path = (settings.opencli_bin or "opencli").strip() or "opencli"
    proc = subprocess.run(
        [bin_path, "profile", "list"],
        capture_output=True, text=True, timeout=10,
    )
    return proc.stdout


def rename_opencli_profile(settings: Settings, context_id: str, alias: str) -> None:
    """调 `opencli profile rename <contextId> <alias>`。"""
    bin_path = (settings.opencli_bin or "opencli").strip() or "opencli"
    subprocess.run(
        [bin_path, "profile", "rename", context_id, alias],
        capture_output=True, text=True, timeout=10, check=True,
    )


def ensure_profile_binding(
    settings: Settings,
    account,
    *,
    discover_timeout_s: float = 10.0,
    poll_interval_s: float = 2.0,
    list_runner=None,
    rename_runner=None,
) -> str | None:
    """确保账号绑定 opencli profile：发现未命名 connected context → rename → 返回 context_id。

    已绑定（account.profile 非空）→ 直接返回。超时/失败 → WARNING + None（不阻断）。
    runner 可注入（测试）；默认调真实 opencli。
    """
    if getattr(account, "profile", None):
        return account.profile

    _list = list_runner or (lambda: list_opencli_profiles(settings))
    _rename = rename_runner or (lambda ctx, alias: rename_opencli_profile(settings, ctx, alias))

    deadline = time.monotonic() + max(discover_timeout_s, 0)
    while True:
        try:
            output = _list()
            parsed = parse_profile_list(output)
            # ① 同名 alias 的 profile 已存在 → 直接复用（幂等，且避免重复 rename）
            #
            # ⚠️ 2026-11-10：这里**只回报**该 context，不在这里写 DB。
            #    调用方（extension-status）只在「读到实例实时 contextId」时才写回 DB，
            #    因为 alias 注册表可能过期（实测把两个账号的 profile 绑反过）。
            for p in parsed:
                if p.connected and p.alias == account.session_name:
                    logger.info("profile 已按别名连接：%s（%s）", p.context_id, p.alias)
                    return p.context_id
            # ② 找「未命名且 connected」的 context 作为绑定候选。
            #    ⚠️ 2026-11-10 修复串号：排除 default profile（daemon 自身的默认连接，
            #    之前它也是 alias=None → 账号1 被错绑到 default、账号2 被错绑到账号1 的 ctx）。
            candidates = [
                p for p in parsed
                if p.connected and p.alias is None and not p.default
            ]
            if candidates:
                ctx = candidates[0].context_id
                try:
                    _rename(ctx, account.session_name)
                    logger.info("profile 自动绑定：%s → %s", ctx, account.session_name)
                    return ctx
                except Exception as exc:
                    logger.warning("profile rename 失败（%s → %s）：%s", ctx, account.session_name, exc)
                    return None
        except Exception as exc:
            logger.warning("profile list 失败：%s", exc)
        if time.monotonic() >= deadline:
            logger.warning("profile 自动绑定超时：%s 未发现未命名 connected context", account.session_name)
            return None
        time.sleep(poll_interval_s)
