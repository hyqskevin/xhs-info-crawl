"""互动数解析：把平台返回的「点赞/收藏数」文本或数值解析为 int。

小红书页面上的点赞数是 DOM 文本，可能是：
- ``"9584"``（纯数字）
- ``"1.2万"`` / ``"3.5k"``（缩写）
- ``"1,234"``（千分位）
- ``"赞"`` / ``""`` / ``None``（拿不到）

统一解析为 int；拿不到 → 返回 None（调用方按「未知 → 放行」处理，
避免因为平台改版导致全部笔记被误杀）。
"""
from __future__ import annotations

import re

# 单位倍率：中文 万/亿，英文 k/m/b
_UNITS: tuple[tuple[str, float], ...] = (
    ("亿", 100_000_000.0),
    ("千万", 10_000_000.0),
    ("百万", 1_000_000.0),
    ("万", 10_000.0),
    ("千", 1_000.0),
    ("w", 10_000.0),
    ("k", 1_000.0),
    ("m", 1_000_000.0),
    ("b", 1_000_000_000.0),
)

_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")
# 明确表示「没有互动数」的文案
_EMPTY_WORDS = ("赞", "收藏", "点赞", "-", "—")


def parse_count(value) -> int | None:
    """解析互动数文本/数值 → int；无法解析返回 None。

    >>> parse_count("9584")
    9584
    >>> parse_count("1.2万")
    12000
    >>> parse_count("赞") is None
    True
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        n = int(value)
        return n if n >= 0 else None

    text = str(value).strip()
    if not text or text in _EMPTY_WORDS:
        return None

    # 去掉千分位逗号与空白
    text = text.replace(",", "").replace(" ", "")
    match = _NUM_RE.search(text)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None

    # 单位后缀（大小写不敏感）
    suffix = text[match.end():].strip().lower()
    for token, factor in _UNITS:
        if suffix.startswith(token):
            return int(round(number * factor))

    return int(round(number))


def parse_count_or_zero(value) -> int:
    """解析失败时返回 0（用于「必须有数」的展示场景，不用于过滤判定）。"""
    parsed = parse_count(value)
    return parsed if parsed is not None else 0
