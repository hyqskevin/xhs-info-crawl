"""浏览器拉起 + opencli 链路打开登录页。

关联 spec: docs/superpowers/specs/2026-08-16-dashboard-open-login-button-design.md

两条路径：
- ``open_xhs_login``：拉系统 Chrome 打开登录页(原行为,保留作为 fallback)
- ``open_xhs_login_via_opencli``：优先 ``opencli browser <profile> open <url>``,
  让 opencli daemon 管的 profile Chrome 打开登录页(用户机器上 profile 仍带 cookie),
  无 profile / daemon 未跑 → fallback 到 ``open_xhs_login``
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


class BrowserLaunchError(RuntimeError):
    pass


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


def _extract_first_profile(daemon_status_text: str) -> str | None:
    """从 ``opencli daemon status`` 输出解析第一个 connected profile 名。

    输出格式(>=v1.8.5)：
        Daemon: running (PID 2423)
        Extension: connected (v1.0.22)
        Profiles: jjm94buu dapsmxcw u42bcdq6
        Port: 19825

    优先取 xhs-account-* 的 profile（任务绑定账号），
    而不是第一个（可能是默认未登录 profile）。
    """
    for line in (daemon_status_text or "").splitlines():
        s = line.strip()
        if s.startswith("Profiles:"):
            parts = s.split(":", 1)[1].strip().split()
            if not parts:
                return None
            for p in parts:
                if p.startswith("xhs-account-"):
                    return p
            return parts[0]
    return None


def open_xhs_login_via_opencli(
    settings,
    *,
    run: Callable[..., Any] = _default_run,
    daemon_status_runner: Callable[..., Any] | None = None,
    fallback_runner: Callable[..., Any] | None = None,
    platform_name: str | None = None,
) -> tuple[str, str]:
    """优先走 opencli daemon 的 profile Chrome 打开登录页。

    返回 ``(url, source)``：
    - source=``opencli``：成功通过 ``opencli browser <profile> open <url>`` 打开

    2026-09-12 收紧：opencli 不可用/未连 profile 时**不再 fallback 到系统 Chrome**
    （用户实测：系统默认浏览器与账号 Chrome 实例无关，打开它只会误导用户）。
    一律 BrowserLaunchError 引导用户走账号配置页。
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

    profile = _extract_first_profile(getattr(status_proc, "stdout", "") or "")
    if not profile:
        raise BrowserLaunchError("opencli daemon 未连任何 profile，请先在 配置中心→账号配置 点击「扫码登录」打开对应 Chrome 实例")

    try:
        run([bin_path, "browser", profile, "open", url], timeout=15)
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        logger.warning("opencli browser open 失败 (%s),不再 fallback,提示用户手动访问", exc)
        raise BrowserLaunchError(
            f"无法通过 opencli 打开 Chrome,请手动访问 {url}（profile={profile}）"
        ) from exc

    logger.info("opencli browser %s open %s 成功", profile, url)
    return url, "opencli"