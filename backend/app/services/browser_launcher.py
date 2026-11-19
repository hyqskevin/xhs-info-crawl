"""浏览器拉起 + opencli 链路打开登录页。

关联 spec: docs/superpowers/specs/2026-08-16-dashboard-open-login-button-design.md

两条路径：
- ``open_xhs_login``：拉系统 Chrome 打开登录页(原行为,保留作为 fallback)
- ``open_xhs_login_via_opencli``：优先 ``opencli browser <profile> open <url>``,
  让 opencli daemon 管的 profile Chrome 打开登录页(用户机器上 profile 仍带 cookie),
  无 profile / daemon 未跑 → fallback 到 ``open_xhs_login``
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


class BrowserLaunchError(RuntimeError):
    pass


# opencli v1 daemon status 的 ``Profiles:`` 行里，扩展版本号（如 v1.0.22 / 1.0.22）
# 与 contextId（8 位十六进制）混排，需要跳过版本号形态的 token
_VERSION_LIKE_RE = re.compile(r"^v?\d+\.\d+(\.\d+)?$")


def _default_run(args: list[str], **kwargs: Any) -> Any:
    """subprocess.run 的默认注入点(便于测试替换)。"""
    kwargs.setdefault("check", False)
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    kwargs.setdefault("timeout", 30)
    return subprocess.run(args, **kwargs)


def open_xhs_login(
    settings,
    *,
    platform_name: str | None = None,
    run: Callable[..., Any] = _default_run,
) -> str:
    """拉系统 Chrome 打开小红书登录页(保留作为 fallback)。

    关联 spec: docs/superpowers/specs/2026-08-16-packaged-default-login-and-mainthread-window-design.md
    """
    platform_name = platform_name or sys.platform
    url = settings.xhs_login_url
    browser = settings.xhs_login_browser
    if platform_name == "darwin":
        command = ["open", "-a", browser, url]
    elif platform_name.startswith("win"):
        command = ["cmd", "/c", "start", "", browser, url]
    else:
        executable = "google-chrome" if browser.lower() == "google chrome" else browser
        command = [executable, url]
    try:
        run(command, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise BrowserLaunchError(f"无法打开 Chrome，请手动访问 {url}") from exc
    return url


def _resolve_opencli_bin(settings) -> str | None:
    bin_name = (getattr(settings, "opencli_bin", "") or "opencli").strip() or "opencli"
    return shutil.which(bin_name)


def _extract_first_profile(
    daemon_status_text: str,
    *,
    preferred_context_ids: list[str] | None = None,
) -> str | None:
    """从 ``opencli daemon status`` 输出解析要使用的 profile contextId。

    支持两种输出格式：

    **v1 文本**（>=1.8.5 <2.0）：
        Daemon: running (PID 2423)
        Extension: connected (v1.0.22)
        Profiles: jjm94buu dapsmxcw u42bcdq6
        Port: 19825

    **v2 JSON**（>=2.0，opencli 2.0.2 实测）：
        {"ok":true,"data":{"profiles":[
            {"contextId":"jjm94buu","extensionConnected":true,...},
            {"contextId":"dapsmxcw","extensionConnected":true,...}]}}

    ⚠️ 2026-11-10 修复：原实现只认 v1 文本行，v2 的 JSON 完全解析不出来
    → 恒返回 None → ``open_xhs_login_via_opencli`` 必抛 BrowserLaunchError。

    选择优先级（从高到低）：
    1. ``preferred_context_ids`` 里的账号绑定 profile（调用方显式指定，最准）
    2. alias 以 ``xhs-account-`` 开头的 profile（账号专属）
    3. 其它已连接且**非默认**的 profile
    4. 默认 profile（opencli ``defaultContextId``，通常是用户日常 Chrome）—— 最后兜底
    """
    connected: list[str] = []
    aliases: dict[str, str] = {}

    stripped = (daemon_status_text or "").strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            data = payload.get("data") or {}
            items = data.get("profiles") or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                ctx = item.get("contextId")
                if not ctx:
                    continue
                ctx = str(ctx)
                # v2 的 daemon status 用 extensionConnected 表示该 profile 扩展是否在线
                is_on = item.get("extensionConnected")
                if is_on is None:
                    is_on = item.get("connected")
                if is_on is False:
                    continue
                connected.append(ctx)
                alias = item.get("alias")
                if alias:
                    aliases[ctx] = str(alias)
    else:
        for line in stripped.splitlines():
            s = line.strip()
            if s.startswith("Profiles:"):
                # v1 文本格式有两种：
                #   ``Profiles: jjm94buu v1.0.22``（单 profile + 扩展版本）
                #   ``Profiles: jjm94buu dapsmxcw u42bcdq6``（多 profile 空格分隔）
                #   ``Profiles: jjm94buu v1.0.22, dapsmxcw v1.0.22``（逗号分隔）
                # → 逗号分段，每段首个 token 是 contextId；无逗号时按空格取，
                #   但要跳过「版本号形态」的 token（v1.0.22 / 1.0.22）
                raw = s.split(":", 1)[1].strip()
                for chunk in raw.split(","):
                    tokens = chunk.split()
                    if not tokens:
                        continue
                    for token in tokens:
                        if _VERSION_LIKE_RE.match(token):
                            continue
                        connected.append(token)

    if not connected:
        return None

    # ① 调用方指定的账号绑定 profile
    if preferred_context_ids:
        for want in preferred_context_ids:
            if want and want in connected:
                return want

    # ② alias 为账号专属（xhs-account-*）
    for ctx in connected:
        if aliases.get(ctx, "").startswith("xhs-account-"):
            return ctx

    # ③ 非默认的其它 profile
    default_ctx = _opencli_default_context_id()
    for ctx in connected:
        if ctx != default_ctx:
            return ctx

    # ④ 兜底：默认 profile（用户日常 Chrome）—— 放最后，绝不优先
    return connected[0]


def _opencli_default_context_id() -> str | None:
    """读 opencli 注册表里的默认 profile（contextId）。

    复用 ``profile_binding.opencli_default_profile``（单一实现，避免两处漂移）。
    """
    try:
        from app.services.profile_binding import opencli_default_profile

        return opencli_default_profile()
    except Exception as exc:  # pragma: no cover - 防御：读取失败不阻断
        logger.warning("opencli 默认 profile 读取失败: %s", exc)
        return None


def open_xhs_login_via_opencli(
    settings,
    *,
    run: Callable[..., Any] = _default_run,
    daemon_status_runner: Callable[..., Any] | None = None,
    fallback_runner: Callable[..., Any] | None = None,
    platform_name: str | None = None,
    preferred_context_ids: list[str] | None = None,
) -> tuple[str, str]:
    """优先走 opencli daemon 的 profile Chrome 打开登录页。

    返回 ``(url, source)``：
    - source=``opencli``：成功通过 ``opencli browser <profile> open <url>`` 打开

    2026-09-12 收紧：opencli 不可用/未连 profile 时**不再 fallback 到系统 Chrome**
    （用户实测：系统默认浏览器与账号 Chrome 实例无关，打开它只会误导用户）。
    一律 BrowserLaunchError 引导用户走账号配置页。

    2026-11-10 新增 ``preferred_context_ids``：调用方传入账号绑定的 contextId，
    优先用它打开 —— 避免落到 opencli 默认 profile（用户日常那个 Chrome），
    也避免"打开的是 A 账号、扫码的是 B 账号"。
    """
    url = settings.xhs_login_url
    bin_path = _resolve_opencli_bin(settings)
    if not bin_path:
        raise BrowserLaunchError(
            f"opencli 不在 PATH，无法打开账号 Chrome 实例；请到 配置中心→账号配置 点「扫码登录」（不会打开系统默认浏览器）"
        )

    status_runner = daemon_status_runner or run
    try:
        status_proc = status_runner([bin_path, "daemon", "status"], timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BrowserLaunchError(f"opencli daemon status 调用失败：{exc}，请先启动 daemon：opencli daemon start") from exc

    if getattr(status_proc, "returncode", 1) != 0:
        raise BrowserLaunchError(f"opencli daemon 未运行（rc={status_proc.returncode}），请先启动：opencli daemon start")

    profile = _extract_first_profile(
        getattr(status_proc, "stdout", "") or "",
        preferred_context_ids=preferred_context_ids,
    )
    if not profile:
        raise BrowserLaunchError("opencli daemon 未连任何 profile，请先在 配置中心→账号配置 点击「扫码登录」打开对应 Chrome 实例")

    try:
        from app.services.opencli_version import browser_args

        run(browser_args(bin_path, profile, "open", url), timeout=15)
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        logger.warning("opencli browser open 失败 (%s),不再 fallback,提示用户手动访问", exc)
        raise BrowserLaunchError(
            f"无法通过 opencli 打开 Chrome,请手动访问 {url}（profile={profile}）"
        ) from exc

    logger.info("opencli browser %s open %s 成功", profile, url)
    return url, "opencli"