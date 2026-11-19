"""单条笔记的流水线阶段：download → OCR → StagedNote；extract + archive → Activity。

阶段 1（``download_note``）：拉取详情 + 图片，生成 StagedNote（状态 DOWNLOADED，未 OCR）；
阶段 1.5（``ocr_staged_note``）：对 StagedNote 的图片集中 OCR，填充 NoteImage 与
combined_text，状态置 OCR_DONE；
阶段 2（``extract_and_save``）：校验活动 + 写 Activity + 归档 + 更新 Note 状态；
向后兼容包装（``process_note``）：单篇三阶段 + 单篇 MiniMax 提取（旧路径，已不
被 ``run_crawl`` 主流程使用，保留以兼容直接调用方）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.core.timeutil import now_cn
import json
import shutil

from sqlalchemy import delete, select

from app.models.activity import Activity
from app.models.keyword_group import KeywordGroup, KeywordGroupCity
from app.models.note import Note, NoteImage
from app.models.task import CrawlTask
from app.services.archive import archive_task_folder, archive_task_result
from app.services.dedup import create_note_duplicate_candidates
from app.services.engagement import parse_count
from app.services.engagement_filter import passes_min_engagement
from app.services.extraction import extract_activities
from app.services.minimax import MiniMaxClient
from app.services.note_id_published_at import note_id_published_at
from app.services.note_identity import extract_platform_note_id
from app.services.ocr import OCRService
from app.services.opencli_adapter import OpenCLIAdapter
from app.services.paddleocr_adapter import PaddleOCREngine
from app.services.pipeline import run_stage

from app.tasks.crawl.runtime import assert_execution_active, log, set_progress


def _parse_excluded_words(json_text: str | None) -> list[str]:
    """解析 KeywordGroup.excluded_words_json 为 list[str]。

    与 settings API 端点（backend/app/api/v1/settings/keyword_groups.py:38）同款行为：
    - 空文本/None → 空 list
    - 非法 JSON → 空 list（不抛错）
    - 仅保留非空字符串
    """
    if not json_text:
        return []
    try:
        parsed = json.loads(json_text)
        return [str(item).strip() for item in parsed if str(item).strip()]
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def load_excluded_words_for_city(db, city: str) -> set[str]:
    """查 city 关联的所有 enabled 关键词组的排除词并集。

    设计动机（P2 #6 审计修复）：替代 download_and_ocr 内部对每条笔记都重复查
    keyword_group_city + excluded_words_json 的 N+1。caller 应在循环外调用一次,
    结果作为参数传入 download_and_ocr。

    行为：
    - 仅查 enabled group + enabled city 绑定
    - 单条非法 JSON → 跳过该 group（不抛错）
    - 无 group 绑 city → 返空 set
    """
    group_ids = db.scalars(
        select(KeywordGroupCity.keyword_group_id)
        .join(KeywordGroup, KeywordGroup.id == KeywordGroupCity.keyword_group_id)
        .where(
            KeywordGroupCity.city_code == city,
            KeywordGroupCity.enabled.is_(True),
            KeywordGroup.enabled.is_(True),
        )
    ).all()
    if not group_ids:
        return set()
    rows = db.execute(
        select(KeywordGroup.excluded_words_json).where(KeywordGroup.id.in_(group_ids))
    ).all()
    excluded: set[str] = set()
    for (json_text,) in rows:
        for w in _parse_excluded_words(json_text):
            excluded.add(w)
    return excluded


def _extract_engagement(detail: dict, field: str) -> int | None:
    """从 opencli note 详情中提取互动数。

    两条通道的字段名（2026-11-11 实测确认）：
    - opencli DOM 通道（normalize_note 展开 field/value）：likes / collects / comments，
      值是 DOM 文本，大数字为「1.2万」形式 → 必须 parse_count 解析
    - API 通道（note_card_to_detail）：like_count / collect_count / comment_count，值是 int
    """
    if not isinstance(detail, dict):
        return None
    candidates = {
        "like_count": ("like_count", "liked_count", "likes"),
        "collect_count": ("collect_count", "collected_count", "collects"),
        "comment_count": ("comment_count", "comments"),
    }.get(field, (field,))
    for key in candidates:
        if key in detail and detail[key] is not None:
            parsed = parse_count(detail[key])
            if parsed is not None:
                return parsed
            # 该候选存在但解析失败（如非数字文本）→ 继续尝试下一候选
    return None


@dataclass
class StagedNote:
    """阶段 1 产出、后续阶段消费的中间结构。

    - note：已写入 DB 的 Note（阶段 1 状态为 DOWNLOADED，阶段 1.5 后为 OCR_DONE）
    - combined_text：标题+正文+OCR 拼接文本，阶段 1 产出时为空串，阶段 1.5 OCR 后填充，
      供 MiniMax/规则提取
    - reference_now：活动日期推断基准（Note.published_at 或 task.started_at）
    - started_at：任务开始时间，用于归档目录
    - image_rows：[(image_path, NoteImage)]，归档时复制图片用（阶段 1.5 填充）
    - images：阶段 1 下载的图片路径列表，供阶段 1.5 OCR
    """

    note: Note
    combined_text: str
    reference_now: datetime
    started_at: datetime
    image_rows: list[tuple]
    images: list = field(default_factory=list)
    needs_ocr: bool = True


def cleanup_incomplete_note(db, source_url: str) -> None:
    platform_note_id = extract_platform_note_id(source_url)
    note = db.scalar(
        select(Note).where(
            Note.platform_note_id == platform_note_id if platform_note_id else Note.source_url == source_url
        )
    )
    if note is None or note.status == "PROCESSED":
        return
    db.execute(delete(Activity).where(Activity.note_id == note.id))
    db.execute(delete(NoteImage).where(NoteImage.note_id == note.id))
    db.delete(note)
    db.commit()


def prepare_existing_note(db, source_url: str) -> bool:
    """Return True when a note is already complete; remove partial legacy rows otherwise."""
    platform_note_id = extract_platform_note_id(source_url)
    note = db.scalar(
        select(Note).where(
            Note.platform_note_id == platform_note_id if platform_note_id else Note.source_url == source_url
        )
    )
    if note is None:
        return False
    has_activity = db.scalar(select(Activity.id).where(Activity.note_id == note.id).limit(1)) is not None
    if note.status == "PROCESSED" or has_activity:
        changed = False
        if note.source_url != source_url:
            note.source_url = source_url
            changed = True
        if note.status != "PROCESSED":
            note.status = "PROCESSED"
            changed = True
        if changed:
            db.commit()
        return True
    cleanup_incomplete_note(db, source_url)
    return False


def filter_pending_notes(db, results: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """过滤掉已 PROCESSED 的笔记，保留待处理/未完成的笔记。

    已 PROCESSED 说明提取阶段已完成，再跑一遍是浪费；DOWNLOADED / OCR_DONE 等
    未完成状态**必须保留** —— 阶段 1.5 的断点恢复依赖它们。

    spec: 2026-09-12-crawl-resume-checkpoint §3.4（简化方案：已 DOWNLOADED 的笔记
    跳过下载，直接进阶段 1.5）
    """
    pending: list[tuple[str, dict]] = []
    for city, item in results:
        source_url = item.get("url") or ""
        platform_note_id = extract_platform_note_id(source_url)
        note = db.scalar(
            select(Note).where(
                Note.platform_note_id == platform_note_id
                if platform_note_id
                else Note.source_url == source_url
            )
        )
        if note is not None and note.status == "PROCESSED":
            continue
        pending.append((city, item))
    return pending


def update_staged_note_ids(db, task: CrawlTask, note_id: str) -> None:
    """把刚下载完成的笔记 ID 记入 resume_state.staged_note_ids。

    阶段 1 每完成一篇即调用，用于阶段 1 中断后的断点恢复。
    """
    if not note_id:
        return
    state = dict(task.resume_state) if isinstance(task.resume_state, dict) else {}
    ids = list(state.get("staged_note_ids") or [])
    if note_id not in ids:
        ids.append(note_id)
    state["staged_note_ids"] = ids
    task.resume_state = state
    db.commit()


def remove_from_staged_note_ids(db, task: CrawlTask, note_id: str) -> None:
    """OCR 完成后把笔记 ID 从 resume_state.staged_note_ids 移除。"""
    if not note_id:
        return
    state = dict(task.resume_state) if isinstance(task.resume_state, dict) else {}
    ids = [i for i in (state.get("staged_note_ids") or []) if i != note_id]
    state["staged_note_ids"] = ids
    task.resume_state = state
    db.commit()


def download_note(
    db,
    task: CrawlTask,
    run_token: str,
    city: str,
    item: dict,
    adapter: OpenCLIAdapter,
    settings,
    excluded_words: set[str] | None = None,
    rate_limiter=None,
    account_key: str = "default",
    min_likes: int = 0,
    min_favorites: int = 0,
) -> StagedNote | None:
    """阶段 1：下载笔记详情 + 图片（不 OCR），返回 StagedNote 或 None（跳过/失败）。

    OCR 由阶段 1.5 ``ocr_staged_note`` 在全部笔记下载完成后集中执行。
    不调用 MiniMax，不写 Activity。保留 assert_execution_active / set_progress 调用。

    excluded_words（P2 #6 新增参数）：caller 预查的 city 级排除词 set。
    - 显式传入 → 跳过内部 DB 查询,直接用传入的 set 判命中
    - 默认 None → 内部 fallback 调 load_excluded_words_for_city 查一次（保持旧调用方行为）
    """
    from app.services.crawl_city_guard import assert_city_code_exists
    from app.services.published_at import extract_published_at

    assert_execution_active(db, task.id, run_token)
    note_url = (item.get("url") or "").strip()
    if not note_url:
        log(db, task.id, "WARNING", f"跳过笔记：url 为空 title={item.get('title', '')!r}")
        return None
    # 多城市博主：若博主实际挂在 [hz] 而任务调度城市是 nb，把 city 改成 hz 让 note.city_code 正确归桶。
    matched_blogger_cities = item.get("_matched_blogger_cities")
    if matched_blogger_cities and city not in matched_blogger_cities and len(matched_blogger_cities) == 1:
        corrected = matched_blogger_cities[0]
        log(
            db, task.id, "WARNING",
            f"博主挂城市 {matched_blogger_cities} 与任务城市 {city!r} 不一致，按博主实际城市修正为 {corrected!r}",
        )
        city = corrected
    # 关键词组排除词过滤（抓取后过滤笔记）：命中关键词但内容含排除词的笔记直接跳过
    matched_kws = item.get("_matched_keywords") or []
    if matched_kws:
        if excluded_words is None:
            # 兼容旧调用方:内部查一次（caller 已优化 → 不会重复触发 N+1）
            excluded_words = load_excluded_words_for_city(db, city)
        if excluded_words:
            title = (item.get("title") or "").strip()
            # 命中排除词？注意：排除词匹配只看 title（这是开放搜索的快速预筛），content 过滤交给后续 OCR 阶段精细化。
            hit = next((w for w in excluded_words if w in title), None)
            if hit:
                log(db, task.id, "INFO", f"关键词组排除词命中：title 含 '{hit}'，跳过 url={note_url}")
                return None
    if not assert_city_code_exists(db, city):
        log(db, task.id, "ERROR", f"city_code 不在 cities 表：{city!r}，跳过该笔记 url={note_url}")
        task.skipped_activities += 1
        return None
    # 断点续跑（spec: 2026-09-12-crawl-resume-checkpoint §3.4 简化方案）：
    # 同任务已 DOWNLOADED/OCR_DONE 的笔记不删档重下，从 DB + 磁盘重建 StagedNote
    resumed = _rebuild_staged_from_db(db, task, note_url, settings)
    if resumed is not None:
        return resumed
    if prepare_existing_note(db, note_url):
        return None

    attempts = settings.pipeline_stage_max_retries
    delay = settings.pipeline_stage_retry_delay_seconds
    started_at = task.started_at or now_cn()
    set_progress(db, task, run_token, "DOWNLOADING", item.get("title") or note_url)
    # 2026-11-09 下载阶段频次控制：原先下载阶段完全无节流 → 账号被小红书降权
    # （API code=-104「您当前登录的账号没有权限访问」+ DOM SECURITY_BLOCK）。
    if rate_limiter is not None:
        waited = rate_limiter.wait(
            account_key,
            guard=lambda: assert_execution_active(db, task.id, run_token),
        )
        if waited > 0.5:
            log(db, task.id, "INFO", f"下载节流：等待 {waited:.1f}s 后再取笔记详情")
    detail = run_stage(lambda: adapter.note(note_url), attempts, delay)
    assert_execution_active(db, task.id, run_token)
    # 2026-11-10：互动数阈值**前置**到详情之后、图片之前。
    # 原先阈值判定在 download_note 返回之后（crawl_task.py），那时图片已全部下载完 ——
    # 一篇 20 图笔记 = 详情 1 次 + 图片 20 次请求白打，这些请求正是账号被风控的主因。
    # 这里拿到详情就能判点赞/收藏，不达标直接返回 None（不入库、不下图）。
    # 注意：min_likes=0 且 min_favorites=0 时本段完全跳过，行为与原来一致。
    if min_likes > 0 or min_favorites > 0:
        note_like = _extract_engagement(detail, "like_count")
        note_collect = _extract_engagement(detail, "collect_count")
        if not passes_min_engagement(note_like, note_collect, min_likes, min_favorites):
            log(
                db, task.id, "INFO",
                f"min engagement filter skipped url={note_url} like={note_like} collect={note_collect} "
                f"threshold_likes={min_likes} threshold_favorites={min_favorites}",
            )
            task.skipped_notes += 1
            db.commit()
            return None
    # 优先级 1：基于 note ID（雪花算法）反推时间戳，精度到秒，最可靠。
    # 优先级 2：DOM 文本解析（"3天前" / "07-19" 等）。
    # 优先级 3：started_at 兜底。
    snowflake_at = note_id_published_at(note_url)
    dom_at = extract_published_at(detail, fallback_now=started_at)
    if snowflake_at is not None:
        published_at = snowflake_at
    elif dom_at is not None:
        published_at = dom_at
    else:
        published_at = None
    if published_at is None:
        log(db, task.id, "INFO", f"未解析真实发布时间：{item.get('title') or note_url}")
    note = Note(
        task_id=task.id,
        platform_note_id=extract_platform_note_id(note_url) or note_url.split("/")[-1].split("?")[0],
        title=item.get("title", ""),
        content=detail.get("content", ""),
        source_url=note_url,
        city_code=city,
        status="DOWNLOADED",
        published_at=published_at,
        raw_data=detail,
        matched_keywords=item.get("_matched_keywords") or [],
        matched_blogger_id=item.get("_matched_blogger_id"),
        matched_blogger_username=item.get("_matched_blogger_username"),
        like_count=_extract_engagement(detail, "like_count"),
        collect_count=_extract_engagement(detail, "collect_count"),
        comment_count=_extract_engagement(detail, "comment_count"),
        # 抖音只取链接：视频直链落 media_url（不下载媒体也能拿到可访问链接）
        media_url=detail.get("play_url") or (detail.get("image_list") or [""])[0] or None,
        # 来源平台：适配器声明（抖音只取链接通道用 douyin）
        platform=getattr(adapter, "platform", "xhs"),
    )
    db.add(note)
    db.flush()
    # 平台媒体策略：抖音不做媒体下载（只取链接，2026-11-05 决策）→ 跳过下载阶段，
    # 避免 images 为空触发「0 图」告警与无意义重试。小红书保持原行为。
    supports_media = bool(getattr(adapter, "supports_media_download", True))
    images: list = []
    if supports_media:
        folder = archive_task_folder(settings.archive_dir, started_at, task.id, city)
        download_dir = folder / ".downloads" / note.platform_note_id
        # 2026-11-10：图片批次节流。
        # 背景：详情请求与图片下载是**两波**请求，原先图片波紧贴详情波发出，
        # 一篇 20 图的笔记 = 详情 1 次 + 图片 20 次连击。
        # 这里在同一账号的时间线上再排一次队，把两波拉开；
        # count_toward_cooldown=False —— 冷却阈值语义是「篇数」，图片不计数。
        if rate_limiter is not None:
            waited = rate_limiter.wait(
                account_key,
                guard=lambda: assert_execution_active(db, task.id, run_token),
                count_toward_cooldown=False,
            )
            if waited > 0.5:
                log(db, task.id, "INFO", f"图片节流：等待 {waited:.1f}s 后再拉取图片")
        images = run_stage(lambda: adapter.download(note_url, download_dir), attempts, delay)
        assert_execution_active(db, task.id, run_token)
        if not images:
            # 0 图可能是未登录/风控（退出码 0 但无产出），不告警会静默产出无图推文（2026-09-07 周报排查）
            log(db, task.id, "WARNING", f"笔记未下载到任何图片，重试一次 url={note_url}")
            images = run_stage(lambda: adapter.download(note_url, download_dir), attempts, delay)
        if not images:
            log(db, task.id, "ERROR", f"笔记图片下载仍为空，该推文将没有图片（常见原因：账号未登录或风控），可检测登录后重爬 url={note_url}")
    else:
        log(db, task.id, "INFO", f"跳过媒体下载（平台只取链接）：url={note_url}")
    task.downloaded_notes += 1
    db.commit()

    # reference_now 必须是"笔记发布当天"对应的本地日期（CST），无年份推断时才正确。
    # 错误做法：把 aware UTC 直接 .replace(tzinfo=None) 会保留 UTC 时间数值却被当本地解析，
    # 导致活动日期推断比实际早 8 小时（同一天内），容易把当天/次日误判成过去。
    # 修正：转 Asia/Shanghai 后归零到 00:00，并向前减 2 天作为推断基准，
    # 避免"凌晨发布的笔记提到当天活动"被误判成上一年（datetime 比较只看数值不区分凌晨）。
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    _CST = ZoneInfo("Asia/Shanghai")
    def _to_local_midnight(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(hour=0, minute=0, second=0, microsecond=0)
        local = value.astimezone(_CST).replace(tzinfo=None)
        return local.replace(hour=0, minute=0, second=0, microsecond=0)
    base_day = _to_local_midnight(note.published_at) if note.published_at else _to_local_midnight(started_at)
    reference_now = base_day - timedelta(days=2)
    return StagedNote(
        note=note,
        combined_text="",  # 阶段 1.5 OCR 后填充
        reference_now=reference_now,
        started_at=started_at,
        image_rows=[],
        images=images,
    )


def ocr_staged_note(db, task: CrawlTask, staged: StagedNote, settings) -> None:
    """阶段 1.5：对已下载的 StagedNote 执行 OCR，填充 NoteImage 行与 combined_text。

    由 run_crawl 在全部笔记下载完成后集中调用；单张 OCR 失败不中断（process 内捕获）。
    ocr_enabled=False 时写 status="disabled" 的 NoteImage 行，Note 状态保持 DOWNLOADED。
    """
    note = staged.note
    attempts = settings.pipeline_stage_max_retries
    delay = settings.pipeline_stage_retry_delay_seconds
    # 抖音只取链接 → 无图可 OCR → 直接跳过 OCR 引擎（省掉 PaddleOCR 模型加载开销）
    has_images = bool(staged.images)
    ocr = (
        OCRService(
            PaddleOCREngine(settings),
            settings.ocr_min_confidence,
            timeout_seconds=float(getattr(settings, "ocr_image_timeout_seconds", 120) or 0),
        )
        if (settings.ocr_enabled and has_images)
        else None
    )
    ocr_texts: list[str] = []
    image_rows: list[tuple] = []
    if ocr:
        # 并行 OCR：process_batch 用 ThreadPoolExecutor 并行处理该篇所有图片，子线程内含重试
        ocr_results = ocr.process_batch(
            staged.images,
            workers=settings.ocr_parallel_workers,
            attempts=attempts,
            delay=delay,
        )
        data_root = settings.data_dir.resolve()
        for index, (image, result) in enumerate(zip(staged.images, ocr_results), 1):
            # storage_key 用相对 data_dir 的路径，与 API 端 FileResponse(data_root / storage_key) 一致
            try:
                storage_key = str(image.resolve().relative_to(data_root))
            except ValueError:
                # image 不在 data_root 下，落到 .downloads/<platform_note_id> 目录（兜底）
                storage_key = str(image)
            image_row = NoteImage(
                note_id=note.id,
                storage_key=storage_key,
                original_url="",  # 小红书图片原始 URL 不持久化（防盗链）；相对路径即足够
                ocr_text=result["text"],
                ocr_status=result["status"],
                ocr_error=result["error"],
            )
            db.add(image_row)
            image_rows.append((image, image_row))
            if result["text"]:
                ocr_texts.append(f"[IMAGE {index}]\n{result['text']}")
    else:
        data_root = settings.data_dir.resolve()
        for image in staged.images:
            try:
                storage_key = str(image.resolve().relative_to(data_root))
            except ValueError:
                storage_key = str(image)
            image_row = NoteImage(
                note_id=note.id,
                storage_key=storage_key,
                original_url="",
                ocr_text="",
                ocr_status="disabled",
                ocr_error="",
            )
            db.add(image_row)
            image_rows.append((image, image_row))
    note.status = "OCR_DONE" if ocr else "DOWNLOADED"
    task.ocr_notes += 1
    staged.image_rows = image_rows
    # 抖音只取链接：把视频链接带进 combined_text，供 LLM 抽取阶段引用
    # getattr 容错：测试用 SimpleNamespace 假 note 可能没有 media_url 字段
    _media_url = getattr(note, "media_url", None)
    media_hint = f"\n视频链接：{_media_url}" if _media_url else ""
    staged.combined_text = (
        f"标题：{note.title}\n正文：{note.content}{media_hint}\n" + "\n".join(ocr_texts)
    )
    db.commit()


def extract_and_save(db, task: CrawlTask, run_token: str, staged: StagedNote, extracted, settings) -> bool:
    """阶段 2：校验活动 + 写 Activity + 归档 + 更新 Note 状态。

    接收已提取的 extracted（list[dict]），不调用 MiniMax。
    返回 True 表示 PROCESSED，False 表示无活动被过滤。
    """
    note = staged.note
    city = note.city_code
    started_at = staged.started_at
    image_rows = staged.image_rows
    set_progress(db, task, run_token, "EXTRACTING", note.title)
    assert_execution_active(db, task.id, run_token)

    from app.services.activity_validator import classify_zero_activity, validate_activities

    classification = classify_zero_activity(note, extracted)
    if classification in {"all_before_publish", "no_activity_signals"}:
        note.status = "NO_ACTIVITIES"
        log(db, task.id, "INFO", f"未提取到有效活动 原因={classification} url={note.source_url}")
        if classification == "all_before_publish" and extracted:
            preview = "; ".join(
                f"{a.get('name')!r}@{a.get('start_time')}" for a in extracted[:5]
            )
            suffix = "" if len(extracted) <= 5 else f" (共 {len(extracted)} 条)"
            log(db, task.id, "INFO", f"被拒绝活动预览：{preview}{suffix}")
        task.extracted_notes += 1
        db.commit()
        set_progress(db, task, run_token, "ARCHIVING", note.title)
        return False
    if classification == "minimax_empty_retryable":
        note.status = "EMPTY_RESULT_RETRYABLE"
        log(db, task.id, "INFO", f"MiniMax 返回空但有信号，可重试 url={note.source_url}")
        task.extracted_notes += 1
        db.commit()
        set_progress(db, task, run_token, "ARCHIVING", note.title)
        return False

    accepted, rejected = validate_activities(note, extracted)
    for reason in rejected:
        log(db, task.id, "INFO", f"跳过活动 原因={reason}")
    if not accepted:
        note.status = "NO_ACTIVITIES"
        log(db, task.id, "INFO", f"全部活动被过滤 url={note.source_url}")
        task.extracted_notes += 1
        db.commit()
        set_progress(db, task, run_token, "ARCHIVING", note.title)
        return False

    for fields in accepted:
        assert_execution_active(db, task.id, run_token)
        activity = Activity(
            note_id=note.id,
            name=fields.get("name") or note.title,
            city_code=city,
            start_time=datetime.fromisoformat(fields["start_time"]) if fields.get("start_time") else None,
            end_time=datetime.fromisoformat(fields["end_time"]) if fields.get("end_time") else None,
            location=fields.get("location") or "",
            price=fields.get("price") or "",
            type=fields.get("type") or "其他",
            source_url=note.source_url,
            source_image_indexes=fields.get("source_image_indexes") or [],
            summary=fields.get("summary") or note.content[:300],
            confidence=float(fields.get("confidence") or 0),
        )
        db.add(activity)
        db.flush()

    set_progress(db, task, run_token, "ARCHIVING", note.title)
    assert_execution_active(db, task.id, run_token)
    task_note_ids = select(Note.id).where(Note.task_id == task.id)
    task_activities = list(db.scalars(select(Activity).where(Activity.note_id.in_(task_note_ids)).order_by(Activity.id)).all())
    archive_task_result(settings.archive_dir, started_at, task.id, note, image_rows, task_activities, city)
    assert_execution_active(db, task.id, run_token)
    create_note_duplicate_candidates(db, note)
    folder = archive_task_folder(settings.archive_dir, started_at, task.id, city)
    # 仅删除当前笔记的下载子目录，避免误删同任务其他笔记已下载的源图
    shutil.rmtree(folder / ".downloads" / note.platform_note_id, ignore_errors=True)
    note.status = "PROCESSED"
    task.extracted_notes += 1
    task.success_notes = task.extracted_notes
    db.commit()
    return True


def process_note(db, task: CrawlTask, run_token: str, city: str, item: dict, adapter: OpenCLIAdapter, settings) -> bool:
    """向后兼容包装：download_note + ocr_staged_note + 单篇 MiniMax 提取 + extract_and_save。

    供直接调用 process_note 的旧路径使用；run_crawl 已改为三阶段流水线，不再走这里。
    单篇场景下"下载后立即 OCR"与旧版 download_and_ocr 行为等价。
    """
    staged = download_note(db, task, run_token, city, item, adapter, settings)
    if staged is None:
        return False
    ocr_staged_note(db, task, staged, settings)
    attempts = settings.pipeline_stage_max_retries
    delay = settings.pipeline_stage_retry_delay_seconds
    if settings.minimax_api_key:
        client = MiniMaxClient(settings)
        try:
            extracted = run_stage(lambda: extract_activities(staged.combined_text, staged.reference_now, lambda text: client.extract_many(text, staged.started_at)), attempts, delay)
        except Exception as exc:
            log(db, task.id, "WARNING", f"MiniMax 提取失败，已降级规则提取：{exc}")
            extracted = extract_activities(staged.combined_text, staged.reference_now, None)
    else:
        extracted = extract_activities(staged.combined_text, staged.reference_now, None)
    return extract_and_save(db, task, run_token, staged, extracted, settings)


# ── ocr-now 端点辅助函数（spec: 2026-09-12-dashboard-ocr-now-button-design.md 修复部分）──────


def _rebuild_staged_from_db(db, task: CrawlTask, note_url: str, settings) -> StagedNote | None:
    """断点续跑：同任务 DOWNLOADED/OCR_DONE 笔记从 DB + 磁盘重建 StagedNote，跳过重新下载。

    - DOWNLOADED：图片按确定性布局从磁盘重建，needs_ocr=True（进阶段 1.5 正常 OCR）；
      磁盘无图返回 None（走原路径删档重下）。
    - OCR_DONE：combined_text 从 NoteImage.ocr_text 重建，needs_ocr=False（跳过阶段 1.5），
      image_rows 从 NoteImage 行恢复（归档需要）。
    - 其他状态/其他任务的笔记返回 None，保持原语义。
    """
    from app.services.note_identity import extract_platform_note_id as _epid

    platform_note_id = _epid(note_url)
    if not platform_note_id:
        return None
    note = db.scalar(select(Note).where(Note.platform_note_id == platform_note_id))
    if note is None or note.task_id != task.id:
        return None
    if note.status not in ("DOWNLOADED", "OCR_DONE"):
        return None

    started_at = task.started_at or now_cn()
    if note.status == "OCR_DONE":
        rows = list(db.scalars(
            select(NoteImage).where(NoteImage.note_id == note.id).order_by(NoteImage.id)
        ).all())
        data_dir = settings.data_dir.resolve()
        image_rows: list[tuple] = []
        ocr_texts: list[str] = []
        for index, row in enumerate(rows, 1):
            image_rows.append((data_dir / row.storage_key, row))
            if row.ocr_text:
                ocr_texts.append(f"[IMAGE {index}]\n{row.ocr_text}")
        combined_text = f"标题：{note.title}\n正文：{note.content}\n" + "\n".join(ocr_texts)
        log(db, task.id, "INFO", f"断点续跑：笔记已 OCR，跳过下载与 OCR [{note_url}]")
        return StagedNote(
            note=note,
            combined_text=combined_text,
            reference_now=compute_reference_now(note.published_at, started_at),
            started_at=started_at,
            image_rows=image_rows,
            images=[],
            needs_ocr=False,
        )
    # DOWNLOADED：从磁盘重建图片
    images = downloaded_images_for_note(settings, started_at, task.id, note.city_code, note.platform_note_id)
    if not images:
        return None
    log(db, task.id, "INFO", f"断点续跑：笔记已下载，跳过下载 [{note_url}]")
    return StagedNote(
        note=note,
        combined_text="",
        reference_now=compute_reference_now(note.published_at, started_at),
        started_at=started_at,
        image_rows=[],
        images=images,
        needs_ocr=True,
    )


def compute_reference_now(published_at: datetime | None, started_at: datetime) -> datetime:
    """计算 reference_now（活动日期推断基准）。

    与 download_note 语义一致：发布当天（CST）归零 − 2 天。
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    _CST = ZoneInfo("Asia/Shanghai")

    def _to_local_midnight(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(hour=0, minute=0, second=0, microsecond=0)
        local = value.astimezone(_CST).replace(tzinfo=None)
        return local.replace(hour=0, minute=0, second=0, microsecond=0)

    base_day = _to_local_midnight(published_at) if published_at else _to_local_midnight(started_at)
    return base_day - timedelta(days=2)


def downloaded_images_for_note(settings, started_at: datetime, task_id: int, city_code: str, platform_note_id: str) -> list:
    """按 download_note 的确定性布局重建已下载图片列表。

    布局：archive_dir/<city>/<iso_week>/task-<id>/.downloads/<platform_note_id>/
    2026-09-12 实测：opencli adapter 会在传入目录下再建一层 <platform_note_id>/ 子目录，
    图片实际是 .downloads/<id>/<id>/<id>_N.jpg 双层嵌套。
    """
    from app.services.archive import archive_task_folder

    folder = archive_task_folder(settings.archive_dir, started_at, task_id, city_code)
    download_dir = folder / ".downloads" / platform_note_id
    if not download_dir.exists():
        return []
    # rglob 覆盖双层嵌套（.downloads/<id>/<id>/<id>_N.jpg）
    return sorted(p for p in download_dir.rglob("*") if p.is_file())


def ocr_note_images(images: list, settings, workers: int | None = None) -> list[dict]:
    """纯 OCR，无 DB，参数全部可 pickle。

    ocr_enabled=False 返回全 disabled 结果。引擎用 PaddleOCREngine 进程内单例
    （子进程 worker 首次调用各自加载一次）。
    """
    if not settings.ocr_enabled:
        return [{"text": "", "status": "disabled", "error": ""} for _ in images]
    ocr = OCRService(
        PaddleOCREngine(settings),
        settings.ocr_min_confidence,
        timeout_seconds=float(getattr(settings, "ocr_image_timeout_seconds", 120) or 0),
    )
    return ocr.process_batch(
        images,
        workers=workers or settings.ocr_parallel_workers,
        attempts=settings.pipeline_stage_max_retries,
        delay=settings.pipeline_stage_retry_delay_seconds,
    )


def apply_ocr_results(db, task: CrawlTask, staged: StagedNote, results: list[dict], settings) -> bool:
    """主线程写回 NoteImage 行 / combined_text / note.status / task.ocr_notes 并 commit。

    幂等守卫：apply 前按 Note.id 重查 status，非 DOWNLOADED（已被按钮或 worker
    另一批处理）→ 跳过并记 log，返回 False——解决按钮与 worker 内存 batch 双写。
    """
    note = db.get(Note, staged.note.id)
    if note is None or note.status != "DOWNLOADED":
        log(db, task.id, "INFO", f"笔记 {staged.note.id} 状态已变更（{note.status if note else 'None'}），跳过 OCR 落库")
        return False

    ocr_texts: list[str] = []
    image_rows: list[tuple] = []
    data_root = settings.data_dir.resolve()
    for index, (image, result) in enumerate(zip(staged.images, results), 1):
        try:
            storage_key = str(image.resolve().relative_to(data_root))
        except ValueError:
            storage_key = str(image)
        image_row = NoteImage(
            note_id=note.id,
            storage_key=storage_key,
            original_url="",
            ocr_text=result["text"],
            ocr_status=result["status"],
            ocr_error=result["error"],
        )
        db.add(image_row)
        image_rows.append((image, image_row))
        if result["text"]:
            ocr_texts.append(f"[IMAGE {index}]\n{result['text']}")

    note.status = "OCR_DONE" if settings.ocr_enabled else "DOWNLOADED"
    task.ocr_notes += 1
    staged.image_rows = image_rows
    staged.combined_text = f"标题：{note.title}\n正文：{note.content}\n" + "\n".join(ocr_texts)
    db.commit()
    return True


def extract_note_activities(staged: StagedNote, settings) -> list[dict]:
    """纯网络提取（MiniMax），无 DB，供线程池。"""
    if settings.minimax_api_key:
        client = MiniMaxClient(settings)
        try:
            return extract_activities(
                staged.combined_text,
                staged.reference_now,
                lambda text: client.extract_many(text, staged.started_at),
            )
        except Exception:
            pass  # 降级规则提取
    return extract_activities(staged.combined_text, staged.reference_now, None)


def process_batch_parallel(db, task: CrawlTask, staged_list: list[StagedNote], settings) -> None:
    """并行处理一批 StagedNote：OCR（进程池）+ LLM 提取（线程池）。

    原则：并行段只跑纯函数，DB 读写全部留在调用方线程串行执行。
    Session 既不能跨进程 pickle，也不能多线程并发 commit。
    """
    from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

    if not staged_list:
        return

    # OCR 阶段：workers>1 走进程池，workers==1 进程内直调
    ocr_workers = settings.ocr_parallel_workers
    if ocr_workers > 1:
        with ProcessPoolExecutor(max_workers=ocr_workers) as pool:
            futures = [
                pool.submit(ocr_note_images, staged.images, settings, 1)
                for staged in staged_list
            ]
            ocr_results_list = [f.result() for f in futures]
    else:
        ocr_results_list = [ocr_note_images(staged.images, settings, 1) for staged in staged_list]

    # 主线程串行落库（幂等守卫在 apply_ocr_results 内）
    for staged, results in zip(staged_list, ocr_results_list):
        apply_ocr_results(db, task, staged, results, settings)

    # LLM 提取阶段：workers>1 走线程池，网络 IO 并行
    llm_workers = settings.llm_parallel_workers
    if llm_workers > 1:
        with ThreadPoolExecutor(max_workers=llm_workers) as pool:
            futures = [
                pool.submit(extract_note_activities, staged, settings)
                for staged in staged_list
            ]
            extracted_list = [f.result() for f in futures]
    else:
        extracted_list = [extract_note_activities(staged, settings) for staged in staged_list]

    # 主线程串行写 DB（extract_and_save 含 commit）
    for staged, extracted in zip(staged_list, extracted_list):
        extract_and_save(db, task, task.run_token, staged, extracted, settings)
