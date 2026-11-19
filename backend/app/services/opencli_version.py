"""opencli CLI 版本探测（模块级共享，带缓存）。

2026-11-06：opencli 升级到 v2.0.2 后，browser 子命令的传参方式变了：
- v1：`browser <session> <cmd>`（session 是位置参数）
- v2：`browser --session <name> <cmd>`（session 是选项参数，**必填**）

v1 形式在 v2 下直接报 `unknown command '<session>'`，多处调用点因此失效。
本模块提供统一的版本探测 + 参数构造，避免各处重复实现。

探测结果按 (bin, mtime) 缓存 —— opencli 升级后 mtime 变化会自动失效缓存。
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

_cache: dict[str, tuple[int, float | None, int]] = {}


def detect_major_version(bin_path: str = "opencli") -> int:
    """探测 opencli 主版本号（1 或 2）。探测失败按 v1 兜底。

    返回 2 表示 `--version` 输出形如 2.x.x。
    """
    key = bin_path or "opencli"
    mtime: float | None = None
    try:
        p = Path(key)
        if p.exists():
            mtime = p.stat().st_mtime
    except OSError:
        mtime = None
    cached = _cache.get(key)
    if cached is not None and cached[1] == mtime:
        return cached[2]

    major = 1
    try:
        proc = subprocess.run(
            [key, "--version"], capture_output=True, text=True, timeout=15
        )
        raw = (proc.stdout or proc.stderr or "").strip()
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
        if match:
            major = int(match.group(1))
    except Exception:
        pass
    _cache[key] = (key, mtime, major)
    return major


def browser_args(bin_path: str, session: str, *parts: str) -> list[str]:
    """构造 browser 子命令参数（v1/v2 自适应）。

    v1: `browser <session> <parts...>`
    v2: `browser --session <session> <parts...>`
    """
    if detect_major_version(bin_path) >= 2:
        return [bin_path, "browser", "--session", session, *parts]
    return [bin_path, "browser", session, *parts]
