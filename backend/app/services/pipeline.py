import re
import time
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from app.services.crawler import AuthenticationRequired
from app.services.note_identity import canonicalize_note_url, extract_platform_note_id

T = TypeVar("T")


def title_matches_keywords(title: str, keywords: list[str]) -> bool:
    """标题是否命中关键词。

    规则：任一关键词的「全部词元」都出现在标题中即命中（AND 语义，按词元切分）。

    ⚠️ 2026-11-05 抖音扩充实测修正：多关键词查询（如「宁波 咖啡」）会搜出
    标题只含其中一词的结果（如「#宁波探店」「#宁波咖啡」），若按整串连续子串匹配
    会把 15/16 条真实命中误判为不命中而跳过。因此按空白/标签分隔切词元，
    要求「每个词元都出现」，任一关键词满足即算命中。

    单关键词行为与旧版一致（词元只有一个 → 等价于子串包含）。
    """
    normalized = (title or "").strip().casefold()
    if not normalized:
        return False
    for keyword in keywords or []:
        raw = (keyword or "").strip().casefold()
        if not raw:
            continue
        # 词元切分：空白 + 常见标签/标点分隔符（#、、，等）
        tokens = [t for t in re.split(r"[\s#，,、。｜|/·\-—_:：]+", raw) if t]
        if not tokens:
            continue
        if all(token in normalized for token in tokens):
            return True
    return False


def run_stage(operation: Callable[[], T], attempts: int, delay_seconds: float) -> T:
    last_error: Exception | None = None
    for attempt in range(max(1, attempts)):
        try:
            return operation()
        except AuthenticationRequired:
            raise
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts and delay_seconds > 0:
                time.sleep(delay_seconds)
    assert last_error is not None
    raise last_error


def deduplicate_results(rows: Iterable[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    seen: dict[str, dict[str, Any]] = {}
    unique = []
    for city, item in rows:
        url = str(item.get("url") or "")
        if not url:
            continue
        platform_note_id = extract_platform_note_id(url)
        identity = f"{city}:{platform_note_id}" if platform_note_id else f"{city}:{canonicalize_note_url(url)}"
        if identity in seen:
            target = seen[identity]
            keywords = target.setdefault("_matched_keywords", [])
            for keyword in item.get("_matched_keywords", []):
                if keyword not in keywords:
                    keywords.append(keyword)
            # Keep the newest signed URL so detail retrieval uses the freshest token.
            target["url"] = url
            continue
        copied = dict(item)
        if "_matched_keywords" in copied:
            copied["_matched_keywords"] = list(dict.fromkeys(copied["_matched_keywords"]))
        seen[identity] = copied
        unique.append((city, copied))
    return unique

