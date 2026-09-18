"""opencli profile 自动发现回填（全自动建档）。

账号 Chrome 实例（ChromePool 池实例，带 Browser Bridge 扩展）首次连上 daemon 时，
自动把 daemon 注册的未命名 contextId `opencli profile rename` 成账号 session_name 别名，
并回填 `xhs_accounts.profile`。

spec: docs/superpowers/specs/2026-09-12-auto-profile-binding-design.md
"""
from __future__ import annotations

import logging
import re
import subprocess
import time
from dataclasses import dataclass

from app.core.config import Settings

logger = logging.getLogger(__name__)

# opencli profile list 行格式（v1.8.5）：
#   "  jjm94buu default — connected v1.0.24"      → ctx=jjm94buu, alias=default
#   "  dapsmxcw xhs-account-1 — connected v1.0.24" → ctx=dapsmxcw, alias=xhs-account-1
#   "  ab12cd34 — connected v1.0.24"              → ctx=ab12cd34, alias=None（未命名）
#   "  u42bcdq6 xhs-account-2 — not connected"     → connected=False
_PROFILE_LINE_RE = re.compile(
    r"^\s*([0-9a-z]{8})\s+(?:(\S+)\s+)?—\s+(connected|not connected)",
    re.MULTILINE,
)


@dataclass
class OpencliProfile:
    context_id: str
    alias: str | None
    connected: bool


def parse_profile_list(output: str) -> list[OpencliProfile]:
    """容错解析 `opencli profile list` 文本。"""
    profiles = []
    for m in _PROFILE_LINE_RE.finditer(output):
        ctx, alias, status = m.group(1), m.group(2), m.group(3)
        profiles.append(OpencliProfile(
            context_id=ctx,
            alias=alias,
            connected=(status == "connected"),
        ))
    return profiles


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
            candidates = [p for p in parse_profile_list(output) if p.connected and p.alias is None]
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
