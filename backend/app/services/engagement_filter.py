"""互动数阈值判定（单一事实源）。

调用方：
- tasks/crawl/notes.py：详情之后、图片之前的前置过滤
- tasks/crawl_task.py：下载阶段兜底过滤（保留旧路径语义）
"""


def passes_min_engagement(
    note_like: int | None,
    note_collect: int | None,
    min_likes: int,
    min_favorites: int,
) -> bool:
    """min engagement 过滤判定。

    - 任一阈值 > 0 且对应字段非 None 且小于阈值 → 不通过（应跳过）。
    - 阈值 = 0：该维度不参与判定。
    - 字段为 None：视为未知放行（不阻断入库，避免抓取失败被误杀）。
    """
    if min_likes > 0 and note_like is not None and note_like < min_likes:
        return False
    if min_favorites > 0 and note_collect is not None and note_collect < min_favorites:
        return False
    return True
