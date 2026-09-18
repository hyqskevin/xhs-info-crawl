"""Celery 抓取任务 facade。

原 ``crawl_task.py`` 1095 行的单文件实现已按职责拆分到 ``app.tasks.crawl.*``
子模块（runtime / accounts / notes / search）。本模块作为 **facade** 兼
**Celery task 入口**，原因如下：

1. **Celery task name 兼容性**：``celery_app`` 的 ``imports`` + ``beat_schedule``
   期望 ``app.tasks.crawl_task.scheduled_dispatch`` 与 ``app.tasks.crawl_task.run``
   两个名字；切换装饰位置会破坏 beat 调度。
2. **测试 monkeypatch 兼容**：24 个测试文件通过
   ``monkeypatch.setattr("app.tasks.crawl_task.X", ...)`` 直接替换本模块符号；
   facade 暴露同名符号后这些 patch 仍生效。
3. **API 与数据库模型导入路径不变**：外部 ``from app.tasks.crawl_task import run_crawl``
   等语句零改动。

按职责拆分的子模块见 ``app.tasks.crawl``。``run_crawl`` / ``scheduled_dispatch`` 的
**任务主体**仍在 facade 内实现（便于通过 facade 模块 globals 解析被 monkeypatch
的 helper）；其余单条笔记处理、搜索、账号/ChromePool、运行守卫等独立职责下放
到子模块。
"""
from __future__ import annotations

from datetime import datetime

from app.core.timeutil import now_cn, to_cn_naive
from types import SimpleNamespace
from uuid import uuid4
import logging

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

# 第三方依赖
from app.core.config import get_settings  # noqa: F401  (re-exported for tests)
from app.core.database import SessionLocal  # noqa: F401  (re-exported for tests)
from app.services.extraction import extract_activities  # noqa: F401  (re-exported for tests)
from app.services.minimax import MiniMaxClient  # noqa: F401  (re-exported for tests)
from app.services.ocr import OCRService  # noqa: F401  (re-exported for tests)
from app.services.opencli_adapter import OpenCLIAdapter  # noqa: F401  (re-exported for tests)
from app.services.paddleocr_adapter import PaddleOCREngine  # noqa: F401  (re-exported for tests)
from app.services.pipeline import deduplicate_results, title_matches_keywords  # noqa: F401
from app.services.browser_launcher import open_xhs_login  # noqa: F401  (re-exported for tests)

# 子模块符号
from app.tasks.crawl.accounts import (  # noqa: F401
    _make_chrome_pool_for_task,
    _resolve_cdp_endpoint_for_account,
    account_profile_alias,
    load_xhs_accounts,
    open_account_login,
    wait_for_login,
)
from app.tasks.crawl.notes import (  # noqa: F401
    StagedNote,
    cleanup_incomplete_note,
    download_note,
    extract_and_save,
    load_excluded_words_for_city,
    ocr_staged_note,
    prepare_existing_note,
    process_note,
)
from app.tasks.crawl.notes import _extract_engagement  # noqa: F401  (re-exported for tests)
from app.tasks.crawl.runtime import (  # noqa: F401
    ExecutionStopped,
    ExecutionSuperseded,
    _BUSY_STATUSES,
    _DISPATCH_TZ,
    assert_execution_active,
    find_opencli,
    finish_stop_if_requested,
    log,
    rate_limit_sleep,
    set_progress,
)
from app.tasks.crawl.search import (  # noqa: F401
    _collect_cities_from_groups,
    _collect_crawl_results,
    _expand_blogger_groups,
    throttled_search,
)

# Celery 实例
from app.tasks.celery_app import celery_app

# 其他 imports（任务主体用）
from app.models.schedule import ScheduledCrawl
from app.models.task import CrawlTask, TaskLog
from app.services.crawler import AuthenticationRequired, CrawlHalted, VerificationRequired
from app.services.schedule_service import record_schedule_failure, record_schedule_success
from app.services.adapter_failover import AdapterAllFailed, run_with_adapter_failover
from app.services.chrome_pool import ChromeLaunchError
from app.services.note_identity import extract_platform_note_id
from app.services.pipeline import run_stage
from app.services.search_rate_limit import SearchRateLimiter
from app.services.opencli_failover import AllAccountsFailed, run_with_failover  # noqa: F401  (TODO#52 导入占位，供外部 monkeypatch/测试引用)


logger = logging.getLogger(__name__)


def _passes_min_engagement(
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


# ============================================================
# Celery task 主体
# ============================================================


def _has_active_task_for_schedule(db, schedule_id: int) -> bool:
    """判断该 schedule 是否有任何活跃 scheduled task(手动/mixed 类型不算)。

    行为 A 应用层判重(`crawl_tasks` 上还有 partial unique index 0028 兜底)。
    spec: docs/superpowers/specs/2026-08-22-schedule-unique-active-and-paused-restart-design.md §2
    """
    return bool(db.scalar(
        select(func.count()).select_from(CrawlTask).where(
            CrawlTask.status.in_(_BUSY_STATUSES),
            CrawlTask.params["type"].as_string() == "scheduled",
            CrawlTask.params["schedule_id"].as_integer() == schedule_id,
        )
    ))


def _find_latest_paused_for_schedule(db, schedule_id: int) -> CrawlTask | None:
    """找该 schedule 最近一条 PAUSED 任务(行为 C:多 schedule 出错时按 schedule_id 精确匹配)。

    spec: docs/superpowers/specs/2026-08-22-schedule-unique-active-and-paused-restart-design.md §3
    """
    return db.scalar(
        select(CrawlTask).where(
            CrawlTask.status == "PAUSED",
            CrawlTask.params["type"].as_string() == "scheduled",
            CrawlTask.params["schedule_id"].as_integer() == schedule_id,
        ).order_by(CrawlTask.id.desc()).limit(1)
    )


@celery_app.task(name="app.tasks.crawl_task.recover_stuck_stop_requests")
def recover_stuck_stop_requests() -> int:
    """每 60s 由 beat 触发：强制落 STOPPED 给卡在 STOP_REQUESTED > STUCK_THRESHOLD_SECONDS 的 task。

    spec: docs/superpowers/specs/2026-08-22-stop-stuck-recovery-design.md
    - watchdog（spec 2026-08-19）覆盖 Event 兜底，但 worker 卡在 MiniMax HTTP / PaddleOCR /
      opencli 子进程时主线程完全不去 assert_execution_active，watchdog set event 后
      仍要等当前调用超时（默认 60s/180s）才会感知。用户感受"卡正在停止很久"。
    - 本 task 是 DB 兜底：周期性扫描 → UPDATE status=STOPPED + 写 WARNING task_log。
    - 返回恢复的 task 数（便于 beat 日志观测）。
    """
    from app.services.stop_recovery import recover_stuck_stop_requests as _recover

    return _recover()


def _restart_existing_paused_task(db, task: CrawlTask) -> None:
    """把现有 PAUSED task 状态翻 PENDING + 新 run_token + 清空运行态字段,然后 run_crawl.delay。

    注意:
    - 复用同一 task.id(spec 行为 B 核心)
    - schedule_id 从 task.params 读取并清对应 schedule 的 cooldown_until
    - 等价于 `POST /tasks/{id}/restart` 的 PAUSED → PENDING 分支,但走批量 worker 路径,不走 API

    spec: docs/superpowers/specs/2026-08-22-schedule-unique-active-and-paused-restart-design.md §3
    """
    task.status = "PENDING"
    task.run_token = str(uuid4())
    task.error_message = None
    task.current_stage = None
    task.current_note = None
    task.finished_at = None
    # 不动 started_at(续跑语义,与 /tasks/{id}/restart 的 PAUSED 分支一致)
    db.add(TaskLog(
        task_id=task.id,
        level="INFO",
        message="熔断冷却到期,自动重新启动原任务",
        created_at=now_cn(),
    ))
    db.commit()

    schedule_id = (task.params or {}).get("schedule_id")
    if schedule_id is not None:
        s = db.get(ScheduledCrawl, schedule_id)
        if s is not None:
            s.cooldown_until = None
            db.commit()
            logger.info(
                "retry_failed_schedules: 重启 task id=%s 已清 schedule id=%s 的 cooldown_until",
                task.id, schedule_id,
            )
        else:
            logger.warning(
                "retry_failed_schedules: 找不到 schedule id=%s (task id=%s), 跳过清 cooldown",
                schedule_id, task.id,
            )

    run_crawl.delay(task.id, task.run_token)


@celery_app.task(name="app.tasks.crawl_task.scheduled_dispatch")
def scheduled_dispatch(now=None) -> None:
    """每分钟由 beat 触发：匹配到点的 enabled 定时任务并创建抓取任务。

    - slot 幂等：last_fired_slot == 当前分钟则跳过（防 beat 重启/重复 tick 重发）；
    - 单任务约束：已有 PENDING/RUNNING/STOP_REQUESTED 任务时跳过本次触发
      （保守语义：定时任务不打断人工任务，与手动 crawl 的"顶替"语义刻意不同）。
    - v0.7.0+2 (spec §2) 新增 schedule 级 busy 校验:同一 schedule 已有任何活跃任务 → 跳过
      (避免 #1+#2 同分钟双发);partial unique index 0028 是 DB 层兜底。
    """
    now = (now or datetime.now(_DISPATCH_TZ)).astimezone(_DISPATCH_TZ)
    slot = now.strftime("%Y-%m-%dT%H:%M")
    db = SessionLocal()
    try:
        # day_of_week == 8 表示"每天触发"，跳过星期匹配
        schedules = db.scalars(
            select(ScheduledCrawl).where(
                ScheduledCrawl.enabled.is_(True),
                (
                    (ScheduledCrawl.day_of_week == 8)
                    | (ScheduledCrawl.day_of_week == now.isoweekday())
                ),
                ScheduledCrawl.hour == now.hour,
                ScheduledCrawl.minute == now.minute,
            )
        ).all()
        if not schedules:
            return
        busy = db.scalar(
            select(func.count()).select_from(CrawlTask).where(CrawlTask.status.in_(_BUSY_STATUSES))
        )
        for schedule in schedules:
            if schedule.last_fired_slot == slot:
                continue
            if busy:
                logger.warning(
                    "scheduled_dispatch: 任务进行中，跳过 schedule id=%s slot=%s", schedule.id, slot
                )
                continue
            # 行为 A:schedule 级 busy 校验,防止同一 schedule 出现并发抓取
            if _has_active_task_for_schedule(db, schedule.id):
                logger.warning(
                    "scheduled_dispatch: schedule id=%s 已有活跃任务,跳过 slot=%s", schedule.id, slot
                )
                continue
            params: dict = {
                "type": "scheduled",
                "city": schedule.city_code,
                "keyword_group_ids": schedule.keyword_group_ids or [],
                "blogger_ids": _expand_blogger_groups(db, schedule.city_code, schedule.blogger_group_ids or []),
                "schedule_id": schedule.id,
                "schedule_name": schedule.name,
                "fired_slot": slot,
            }
            if schedule.recent_filter:
                params["recent_filter"] = schedule.recent_filter
            task = CrawlTask(type="scheduled", status="PENDING", params=params)
            try:
                db.add(task)
                db.commit()
                db.refresh(task)
            except IntegrityError as exc:
                # DB partial unique index 0028 兜底,唯一约束触发 → 跳过本轮
                db.rollback()
                logger.warning(
                    "scheduled_dispatch: schedule id=%s 唯一约束触发,跳过: %s", schedule.id, exc
                )
                continue
            schedule.last_fired_slot = slot
            db.commit()
            run_crawl.delay(task.id, task.run_token)
            busy = True  # 同一 tick 后续 schedule 不再叠加任务
    finally:
        db.close()


@celery_app.task(name="app.tasks.crawl_task.retry_failed_schedules")
def retry_failed_schedules(now=None) -> None:
    """每 1 分钟由 beat 触发：扫描 cooldown_until<=now 的 enabled schedule，自动再发一次抓取。

    spec: docs/superpowers/specs/2026-08-19-schedule-circuit-breaker-retry-design.md
    - 冷却到期后无需人工，自动重启（尊重 _BUSY_STATUSES 单任务约束，忙则等下一轮）。
    - params 带 ``restart_after_failure`` 标记，便于追踪/审计是熔断恢复触发。

    spec (v0.7.0+2) 行为 B + 行为 C 改造:
    - 行为 B:若该 schedule 有 PAUSED task → restart 复用原 task(不清 task,只翻 PENDING + 新 token)
    - 行为 C:多 schedule 出错各自 restart 各自的,严格按 schedule_id 匹配,不混淆
    - 兜底:无 PAUSED 且无活跃 → 新建一条 PENDING(沿用旧逻辑,保留审计兼容)
    - 行为 A:已有活跃任务 → 跳过(防 #1 违例)
    """
    now = now or now_cn()
    if now.tzinfo is not None:
        now = to_cn_naive(now)
    db = SessionLocal()
    try:
        busy = db.scalar(
            select(func.count()).select_from(CrawlTask).where(CrawlTask.status.in_(_BUSY_STATUSES))
        )
        schedules = db.scalars(
            select(ScheduledCrawl).where(
                ScheduledCrawl.enabled.is_(True),
                ScheduledCrawl.cooldown_until.isnot(None),
                ScheduledCrawl.cooldown_until <= now,
            )
        ).all()
        for s in schedules:
            if busy:
                continue
            # 行为 B:先找该 schedule 现有 PAUSED task → restart 复用(spec v0.7.0+2 §3)
            paused = _find_latest_paused_for_schedule(db, s.id)
            if paused is not None:
                _restart_existing_paused_task(db, paused)
                # 不设 busy=True:复用 task 不"并发新增",每个 schedule 独立 restart 各自的 PAUSED 互不干扰
                continue
            # 兜底:schedule 级 busy(用户已手动重启/有活跃任务) → 跳过
            if _has_active_task_for_schedule(db, s.id):
                logger.warning(
                    "retry_failed_schedules: schedule id=%s 已有活跃任务,跳过", s.id
                )
                continue
            # 兜底:无 PAUSED(用户手动删了) → 走新建路径(保留审计兼容)
            params: dict = {
                "type": "scheduled",
                "city": s.city_code,
                "keyword_group_ids": s.keyword_group_ids or [],
                "blogger_ids": _expand_blogger_groups(db, s.city_code, s.blogger_group_ids or []),
                "schedule_id": s.id,
                "schedule_name": s.name,
                "fired_slot": s.last_fired_slot or datetime.now(_DISPATCH_TZ).strftime("%Y-%m-%dT%H:%M"),
                "restart_after_failure": True,
            }
            if s.recent_filter:
                params["recent_filter"] = s.recent_filter
            task = CrawlTask(type="scheduled", status="PENDING", params=params)
            try:
                db.add(task)
                db.commit()
                db.refresh(task)
            except IntegrityError as exc:
                # DB partial unique index 0028 兜底
                db.rollback()
                logger.warning(
                    "retry_failed_schedules: schedule id=%s 唯一约束触发: %s", s.id, exc
                )
                continue
            s.cooldown_until = None
            db.commit()
            run_crawl.delay(task.id, task.run_token)
            busy = True
    finally:
        db.close()


@celery_app.task(name="app.tasks.crawl_task.run", bind=True)
def run_crawl(self, task_id: int, run_token=None) -> None:
    """三阶段流水线：逐篇 download → 集中 OCR（阶段 1.5）→ 批量 MiniMax + extract + archive。

    函数体内的 helper 引用（``SessionLocal`` / ``OpenCLIAdapter`` / ``download_note``
    / ``extract_and_save`` / ``throttled_search`` 等）通过本模块 globals 解析——
    这样测试中 ``monkeypatch.setattr("app.tasks.crawl_task.X", ...)`` 能影响 run_crawl
    的实际行为。
    """
    db = SessionLocal()
    if not run_token:
        db.close()
        return
    claimed = db.execute(
        update(CrawlTask)
        .where(
            CrawlTask.id == task_id,
            CrawlTask.status == "PENDING",
            CrawlTask.run_token == run_token,
        )
        .values(status="RUNNING", current_stage="SEARCHING", current_note=None, error_message=None)
    )
    db.commit()
    if claimed.rowcount != 1:
        db.close()
        return
    # 启动 stop_watchdog：兜底处理 in-process 阻塞调用（用户 2026-08-19 反馈 task29 卡死场景）。
    # 关联 spec: docs/superpowers/specs/2026-08-19-crawl-stop-watchdog-design.md
    from app.services.stop_watchdog import StopWatchdog
    from app.tasks.crawl.runtime import stop_event_scope

    watchdog = StopWatchdog(task_id, run_token)
    watchdog.start()
    try:
        with stop_event_scope(watchdog.stop_event):
            _run_crawl_body(task_id, run_token, db, watchdog.stop_event)
    finally:
        watchdog.stop(timeout=2.0)


def _run_crawl_body(task_id: int, run_token: str, db, stop_event) -> None:
    task = db.get(CrawlTask, task_id)
    settings = get_settings()
    if find_opencli(settings.opencli_bin) is None:
        message = (
            f"opencli 不可用：未找到命令 {settings.opencli_bin!r}"
            "（请运行 npm install -g @jackwener/opencli 或在 .env 配置 OPENCLI_BIN 指向其绝对路径）"
        )
        task.status = "FAILED"
        task.error_message = message
        task.current_stage = None
        task.finished_at = now_cn()
        db.commit()
        log(db, task.id, "ERROR", message)
        db.close()
        return
    accounts = load_xhs_accounts(db)
    if not accounts:
        # 2026-09-12（spec account-profile-binding §4）：废除「无账号回退默认 session
        # xhs-crawler」——默认 Browser Bridge profile 是用户日常 Chrome（未登录小红书），
        # 抓取落上去只产出无效结果
        message = "没有已启用的小红书账号，请先在「配置中心-小红书账号配置」新增并启用账号"
        task.status = "FAILED"
        task.error_message = message
        task.current_stage = None
        task.finished_at = now_cn()
        db.commit()
        log(db, task.id, "ERROR", message)
        db.close()
        return
    # 为每个有 cdp_port 的账号启动独立 Chrome 实例（ChromePool）
    # 缺 cdp_port 的账号回退默认 Chrome Browser Bridge（向后兼容）
    chrome_pool = None
    if any(getattr(a, "cdp_port", None) is not None for a in accounts):
        try:
            chrome_pool = _make_chrome_pool_for_task(settings, db, accounts)
        except ChromeLaunchError as exc:
            log(db, task_id, "ERROR", f"Chrome 实例启动失败：{exc}")
            chrome_pool = None  # 退化为默认 CDP（向原 Chrome Browser Bridge）
    account_index = 0
    # 默认 session（无账号配置）不传 profile_alias 以保持向后兼容
    default_profile_alias = account_profile_alias(accounts[0])
    adapter = OpenCLIAdapter(
        settings,
        session=accounts[0].session_name,
        cdp_endpoint=_resolve_cdp_endpoint_for_account(accounts[0], chrome_pool),
        profile_alias=default_profile_alias,
    )
    # 注册 task_id 到 adapter 让 run() 自动绑定 PID（如果 adapter 支持）
    if hasattr(adapter, "bind_task"):
        adapter.bind_task(
            task.id,
            run_token,
            execution_guard=lambda: assert_execution_active(db, task.id, run_token, stop_event),
            warning_sink=lambda message: log(db, task.id, "WARNING", message),
        )
    try:
        if task.started_at is None:
            task.started_at = now_cn()
        db.commit()
        log(db, task.id, "INFO", "登录预检：检查小红书登录状态")
        adapter.check_login()
        log(db, task.id, "INFO", "登录预检通过")
        results: list = []
        discovery_failures = 0
        consecutive_failures = 0

        rate_limiter = SearchRateLimiter(settings.search_interval_min, settings.search_interval_max)

        def _run_throttled_search(query: str, recent: str):
            return throttled_search(db, settings, task, adapter, query, recent, run_token, rate_limiter)

        # 断点续跑：resume_state 有效且搜索已完成 → 跳过搜索阶段（spec: 2026-09-12-crawl-resume-checkpoint §2.2）
        resume = task.resume_state if isinstance(task.resume_state, dict) else None
        if resume and resume.get("version") == 1 and resume.get("search_completed"):
            results = [(r[0], r[1]) for r in (resume.get("search_results") or [])]
            discovery_failures = 0
            log(
                db, task.id, "INFO",
                f"断点续跑：跳过搜索阶段，恢复 {len(results)} 篇结果"
                f"（已完成发现 {len(resume.get('bloggers') or [])} 个博主 / {len(resume.get('keywords') or [])} 个关键词）",
            )
        else:
            results, discovery_failures = _collect_crawl_results(
                db, settings, task, adapter, _run_throttled_search, run_token,
            )

        results = deduplicate_results(results)
        task.total_notes = len(results)
        db.commit()

        def on_failure(entry, exc: Exception) -> None:
            db.rollback()
            cleanup_incomplete_note(db, entry[1]["url"])
            current = db.get(CrawlTask, task.id)
            current.failed_notes += 1
            current.error_message = str(exc)
            db.commit()
            log(db, current.id, "ERROR", f"笔记处理失败 [{entry[1]['url']}]：{exc}")
            # 失败也计入 staged_notes（让账号轮询能触发，避免连续失败卡在同一账号）
            staged_notes.append(SimpleNamespace(note=None, combined_text="", reference_now=None))

        def reset_adapter_session(current_adapter: OpenCLIAdapter, reason: str) -> OpenCLIAdapter:
            """强制重建 CDP 连接，释放 Chrome profile 状态。失败仅 WARNING，不中断任务。"""
            try:
                current_adapter.close_session()
            except Exception as exc:
                log(db, task.id, "WARNING", f"adapter.close_session 失败（{reason}，忽略继续）：{exc}")
            new_adapter = OpenCLIAdapter(
                settings,
                session=accounts[account_index].session_name,
                cdp_endpoint=_resolve_cdp_endpoint_for_account(accounts[account_index], chrome_pool),
                # 默认 session（id=None）不注入 profile_alias，保持向后兼容
                profile_alias=account_profile_alias(accounts[account_index]),
            )
            if hasattr(new_adapter, "bind_task"):
                new_adapter.bind_task(
                    task.id,
                    run_token,
                    execution_guard=lambda: assert_execution_active(db, task.id, run_token, stop_event),
                    warning_sink=lambda message: log(db, task.id, "WARNING", message),
                )
            return new_adapter

        def refresh_token_pool(entry) -> None:
            """token 池刷新：用 entry 的 _matched_keywords 重新跑 throttled_search，按 platform_note_id 匹配替换 URL。"""
            matched_keywords = entry[1].get("_matched_keywords") or []
            if not matched_keywords:
                return
            query = f"{entry[0]} {matched_keywords[0]}"
            log(db, task.id, "INFO", f"触发 token 池刷新：重新搜索 {query!r}")
            new_items = throttled_search(db, settings, task, adapter, query, "")
            if not new_items:
                log(db, task.id, "WARNING", "token 池刷新失败：throttled_search 返回空，跳过替换")
                return
            current_note_id = extract_platform_note_id(entry[1].get("url", ""))
            if not current_note_id:
                return
            for new_item in new_items:
                new_note_id = extract_platform_note_id(new_item.get("url", ""))
                if new_note_id == current_note_id:
                    entry[1]["url"] = new_item["url"]
                    log(db, task.id, "INFO", f"token 池刷新成功：note_id={current_note_id[:8]}... 替换为新 URL")
                    return

        attempts = settings.pipeline_stage_max_retries
        delay = settings.pipeline_stage_retry_delay_seconds

        # 阶段 1：逐篇下载详情 + 图片（串行，opencli 不支持并发；OCR 延后到阶段 1.5 集中执行）
        staged_notes: list = []
        empty_streak = 0  # 连续空详情熔断计数器
        empty_threshold = max(1, settings.crawl_empty_detail_threshold)  # 防 0/负数
        reset_interval = max(0, settings.crawl_session_reset_interval)  # 0 表示禁用

        # 任务级 min engagement 阈值：组配置为准（spec §6.2 不再 city 级重算）
        from app.services.crawl_scope import resolve_crawl_scope

        scope = resolve_crawl_scope(db, None, task.params)
        # P2 #6: per-city cache for excluded words (avoids per-note N+1 DB queries).
        excluded_words_cache = {}
        for entry in results:
            if finish_stop_if_requested(db, task.id, run_token):
                return
            try:
                matched_keywords = entry[1].get("_matched_keywords")
                if matched_keywords and not title_matches_keywords(entry[1].get("title", ""), matched_keywords):
                    task.skipped_notes += 1
                    db.commit()
                    log(db, task.id, "INFO", f"标题未包含关键词，已跳过 [{entry[1]['url']}] 标题={entry[1].get('title', '')!r} 关键词={matched_keywords}")
                    # 修复(2026-09-01 P2 #3a): 健康跳过路径应清零 consecutive_failures，
                    # 避免之前累积的计数让后续真实失败更快触发熔断。
                    consecutive_failures = 0
                    continue
                staged = download_note(
                    db, task, run_token, entry[0], entry[1], adapter, settings,
                    excluded_words=excluded_words_cache.setdefault(entry[0], load_excluded_words_for_city(db, entry[0])),
                )
                if staged is not None:
                    # min engagement 过滤：组配置阈值不达标时跳过不入库
                    # 用 getattr 兼容测试中的 SimpleNamespace fake（不必显式带 like/collect 字段）
                    note_like = getattr(staged.note, "like_count", None)
                    note_collect = getattr(staged.note, "collect_count", None)
                    if not _passes_min_engagement(
                        note_like,
                        note_collect,
                        scope.min_likes,
                        scope.min_favorites,
                    ):
                        log(
                            db, task.id, "INFO",
                            f"min engagement filter skipped url={entry[1]['url']} "
                            f"like={note_like} collect={note_collect} "
                            f"threshold_likes={scope.min_likes} threshold_favorites={scope.min_favorites}",
                        )
                        db.delete(staged.note)
                        db.commit()
                        continue
                    # 连续空详情熔断：note.content 视为空触发风控熔断
                    if not staged.note.content or not staged.note.content.strip():
                        empty_streak += 1
                        log(db, task.id, "WARNING", f"详情为空 {empty_streak}/{empty_threshold} url={entry[1]['url']}")
                        # 阈值 - 2 时尝试 token 池刷新（默认 5 - 2 = 3），早介入避免浪费剩余缓冲
                        # 仅当 entry 带 _matched_keywords（搜索结果）才刷新；博主条目无关键词，无刷新意义
                        if empty_streak == empty_threshold - 2 and entry[1].get("_matched_keywords"):
                            old_url = entry[1]["url"]
                            refresh_token_pool(entry)
                            if entry[1]["url"] != old_url:
                                # 刷新成功：用新 URL 重抓当前 entry
                                db.rollback()
                                cleanup_incomplete_note(db, old_url)
                                retry_staged = download_note(
                                    db, task, run_token, entry[0], entry[1], adapter, settings,
                                    excluded_words=excluded_words_cache.setdefault(entry[0], load_excluded_words_for_city(db, entry[0])),
                                )
                                if retry_staged is not None:
                                    if retry_staged.note.content and retry_staged.note.content.strip():
                                        log(db, task.id, "INFO", f"token 池刷新后重抓成功 url={entry[1]['url']}")
                                        empty_streak = 0
                                        staged_notes.append(retry_staged)
                                        continue
                                    else:
                                        # 重抓仍空，按空详情继续累计
                                        staged = retry_staged
                                        empty_streak += 1
                                        log(db, task.id, "WARNING", f"token 池刷新后重抓仍为空 {empty_streak}/{empty_threshold} url={entry[1]['url']}")
                        if empty_streak >= empty_threshold:
                            raise CrawlHalted(
                                f"连续 {empty_streak} 篇笔记详情为空，疑似触发小红书风控。"
                                "请在 Chrome 重新打开小红书后点击「继续抓取」"
                            )
                    else:
                        empty_streak = 0
                    staged_notes.append(staged)
                    # 周期性重置 adapter 释放 Chrome profile 累积
                    if reset_interval and len(staged_notes) % reset_interval == 0:
                        log(db, task.id, "INFO", f"已处理 {len(staged_notes)} 篇，重置 adapter 释放 Chrome profile")
                        adapter = reset_adapter_session(adapter, f"周期性 reset @ {len(staged_notes)} 篇")
                    # 多账号轮询：每抓 N 篇主动切到下一个账号（避免触发频率限制）
                    # 仅当 ≥2 个账号时切；单账号 / 默认 session 时跳过
                    # 失败也计入 staged_notes（让轮询能触发，避免连续失败卡在同一账号）
                    rotation_n = getattr(settings, "account_rotation_notes", 25) or 0
                    if (
                        rotation_n > 0
                        and len(accounts) >= 2
                        and all(getattr(a, "cdp_port", None) is not None for a in accounts)
                        and len(staged_notes) % rotation_n == 0
                    ):
                        next_idx = (account_index + 1) % len(accounts)
                        old_name = accounts[account_index].name
                        new_name = accounts[next_idx].name
                        log(
                            db,
                            task.id,
                            "INFO",
                            f"账号轮询：每 {rotation_n} 篇切换一次，{old_name!r} → {new_name!r}（已抓 {len(staged_notes)} 篇）",
                        )
                        account_index = next_idx
                        adapter = OpenCLIAdapter(
                            settings,
                            session=accounts[account_index].session_name,
                            cdp_endpoint=_resolve_cdp_endpoint_for_account(accounts[account_index], chrome_pool),
                            profile_alias=account_profile_alias(accounts[account_index]),
                        )
                        if hasattr(adapter, "bind_task"):
                            adapter.bind_task(
                                task.id,
                                run_token,
                                execution_guard=lambda: assert_execution_active(db, task.id, run_token, stop_event),
                                warning_sink=lambda message: log(db, task.id, "WARNING", message),
                            )
                # 正常返回（含标题不匹配/已存在等跳过）说明链路健康，连续失败计数清零
                consecutive_failures = 0
            except ExecutionStopped:
                db.rollback()
                cleanup_incomplete_note(db, entry[1]["url"])
                finish_stop_if_requested(db, task.id, run_token)
                return
            except ExecutionSuperseded:
                db.rollback()
                return
            except CrawlHalted:
                # 详情空值熔断等 CrawlHalted 由 for 循环抛出；阶段 1 不吞咽，重新向上传播
                # 让 run_crawl 顶部 except (CrawlHalted) 处理（写 PAUSED + error_message）
                raise
            except (AuthenticationRequired, VerificationRequired) as exc:
                # 当前账号失效（未登录/扫码超时/风控验证）：
                # ① 主动登出失效账号（清 cookie）+ 释放其 Chrome 实例
                # ② run_with_adapter_failover 链式探测：primary=失效账号本身（重给一次
                #    扫码/重试机会）→ 其后所有账号；未登录的自动打开登录页并同步等待扫码
                # ③ 首个登录成功的账号重试当前笔记一次；全部失败 → CrawlHalted(PAUSED)
                # spec: docs/superpowers/specs/2026-09-01-crawl-task-failover-integration-design.md
                db.rollback()
                cleanup_incomplete_note(db, entry[1]["url"])
                # ① 主动登出当前失效账号（失败静默，不阻断切换）
                try:
                    adapter.logout()
                except Exception:  # noqa: BLE001
                    pass
                if chrome_pool is not None:
                    try:
                        chrome_pool.release(accounts[account_index].session_name)
                    except Exception:  # noqa: BLE001
                        pass
                # ② 链式 failover：primary → fallbacks
                failed_account = accounts[account_index]
                fallbacks = accounts[account_index + 1:]
                switched = False

                def _failover_adapter_factory(account, _settings):
                    if chrome_pool is not None:
                        try:
                            chrome_pool.acquire(account.session_name)
                        except Exception:  # noqa: BLE001
                            pass
                    return OpenCLIAdapter(
                        settings,
                        session=account.session_name,
                        cdp_endpoint=_resolve_cdp_endpoint_for_account(account, chrome_pool),
                        # 默认 session（id=None 的 SimpleNamespace）不注入 profile_alias，保持向后兼容
                        profile_alias=account_profile_alias(account),
                    )

                def _failover_bind_task(new_adapter):
                    if hasattr(new_adapter, "bind_task"):
                        new_adapter.bind_task(
                            task.id,
                            run_token,
                            execution_guard=lambda: assert_execution_active(db, task.id, run_token, stop_event),
                            warning_sink=lambda message: log(db, task.id, "WARNING", message),
                        )

                def _failover_command(new_adapter, account):
                    nonlocal adapter, consecutive_failures
                    # 后续笔记继续用链上当前账号的 adapter
                    adapter = new_adapter
                    # 已登录直接可用；未登录则打开其登录页并同步等待扫码
                    logged = False
                    try:
                        raw = new_adapter.check_login()
                        logged = bool(raw and raw.get("logged_in"))
                    except Exception:  # noqa: BLE001
                        logged = False
                    if not logged:
                        log(db, task.id, "INFO", f"账号 {account.name!r} 未登录，打开登录页等待扫码")
                        try:
                            open_account_login(new_adapter, settings)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            wait_for_login(new_adapter, settings)
                        except (AuthenticationRequired, VerificationRequired):
                            # 该账号扫码超时 → 链式试下一个账号
                            log(db, task.id, "WARNING", f"账号 {account.name!r} 登录等待超时，尝试下一个账号")
                            raise
                    if account is not failed_account:
                        log(db, task.id, "INFO", f"账号 {failed_account.name!r} 失效（{exc}），切换并自动登录到 {account.name!r}")
                    # 用该账号重试当前笔记一次
                    try:
                        staged = download_note(
                            db, task, run_token, entry[0], entry[1], new_adapter, settings,
                            excluded_words=excluded_words_cache.setdefault(entry[0], load_excluded_words_for_city(db, entry[0])),
                        )
                    except (AuthenticationRequired, VerificationRequired) as retry_exc:
                        # 该账号登录后仍失效 → 链式试下一个账号
                        db.rollback()
                        cleanup_incomplete_note(db, entry[1]["url"])
                        log(db, task.id, "WARNING", f"切换并登录账号 {account.name!r} 后仍失效：{retry_exc}，尝试下一个账号")
                        raise
                    except (ExecutionStopped, ExecutionSuperseded):
                        # 控制流异常：交给 no_retry_exceptions 直通上层处理
                        db.rollback()
                        cleanup_incomplete_note(db, entry[1]["url"])
                        raise
                    except Exception as retry_exc:  # noqa: BLE001
                        # 非账号性失败（opencli 超时等）：按笔记失败处理，停止链式，跳过本篇
                        on_failure(entry, retry_exc)
                        return None
                    if staged is not None:
                        staged_notes.append(staged)
                        consecutive_failures = 0
                    return None

                def _failover_on_success(used_account):
                    nonlocal account_index, switched
                    account_index = accounts.index(used_account)
                    switched = True

                try:
                    run_with_adapter_failover(
                        command=_failover_command,
                        primary_account=failed_account,
                        fallback_accounts=fallbacks,
                        adapter_factory=_failover_adapter_factory,
                        settings=settings,
                        bind_task=_failover_bind_task,
                        on_success=_failover_on_success,
                        no_retry_exceptions=(ExecutionStopped, ExecutionSuperseded),
                    )
                except AdapterAllFailed as failover_exc:
                    if not switched:
                        raise CrawlHalted(
                            f"所有账号均已失效，请扫码登录后继续。最近错误：{exc}"
                        ) from failover_exc
            except Exception as exc:
                consecutive_failures += 1
                on_failure(entry, exc)
                # 连续失败达到阈值视为系统性问题（登录态掉线/风控/opencli 异常），
                # 熔断为 PAUSED 交给用户决策，避免整批笔记逐篇失败空跑
                if consecutive_failures >= settings.consecutive_note_failure_limit:
                    raise CrawlHalted(
                        f"已连续 {consecutive_failures} 篇笔记处理失败，疑似登录态失效或触发风控。"
                        f"最近一次错误：{exc}。请检查浏览器登录/验证状态后点「检测登录并继续」，或「结束抓取」。"
                    )

        # 阶段 1.5：集中 OCR（全部下载完成后执行；逐篇之间响应停止请求）
        for staged in staged_notes:
            if getattr(staged, "note", None) is None:
                # 下载失败占位（on_failure 追加的 SimpleNamespace），不进 OCR
                continue
            if not getattr(staged, "needs_ocr", True):
                # 断点续跑恢复的 OCR_DONE 笔记：combined_text 已重建，不重复 OCR
                continue
            try:
                set_progress(db, task, run_token, "OCR", staged.note.title)
                assert_execution_active(db, task.id, run_token)
                ocr_staged_note(db, task, staged, settings)
            except ExecutionStopped:
                db.rollback()
                finish_stop_if_requested(db, task.id, run_token)
                return
            except ExecutionSuperseded:
                db.rollback()
                return

        # 阶段 2：批量并行 MiniMax + 写 DB
        if staged_notes:
            if settings.minimax_api_key:
                client = MiniMaxClient(settings)
                texts = [s.combined_text for s in staged_notes]
                reference = staged_notes[0].reference_now
                try:
                    payloads = run_stage(
                        lambda: client.extract_many_parallel(texts, reference),
                        attempts, delay,
                    )
                except Exception as exc:
                    log(db, task.id, "WARNING", f"MiniMax 批量提取失败，降级规则提取：{exc}")
                    extracted_list = [extract_activities(s.combined_text, s.reference_now, None) for s in staged_notes]
                else:
                    # 复用 extract_activities 的 normalize 逻辑：llm callable 直接返回预提取的 payload
                    extracted_list = [
                        extract_activities(s.combined_text, s.reference_now, lambda _text, p=payload: p)
                        for s, payload in zip(staged_notes, payloads)
                    ]
            else:
                extracted_list = [extract_activities(s.combined_text, s.reference_now, None) for s in staged_notes]

            for staged, extracted in zip(staged_notes, extracted_list):
                if getattr(staged, "note", None) is None:
                    # 下载失败占位（on_failure 追加的 SimpleNamespace），只用于账号轮询计数，
                    # 不进 OCR/提取，否则 extract_and_save 对 note=None 直接 AttributeError
                    continue
                if finish_stop_if_requested(db, task.id, run_token):
                    return
                try:
                    extract_and_save(db, task, run_token, staged, extracted, settings)
                except ExecutionStopped:
                    db.rollback()
                    finish_stop_if_requested(db, task.id, run_token)
                    return
                except ExecutionSuperseded:
                    db.rollback()
                    return
                except AuthenticationRequired:
                    raise
                except Exception as exc:
                    db.rollback()
                    current = db.get(CrawlTask, task.id)
                    current.failed_notes += 1
                    current.error_message = str(exc)
                    db.commit()
                    log(db, task.id, "ERROR", f"笔记保存失败 [{staged.note.source_url}]：{exc}")
        if finish_stop_if_requested(db, task.id, run_token):
            return
        task = db.get(CrawlTask, task.id)
        task.status = "COMPLETED_WITH_ERRORS" if task.failed_notes or discovery_failures else "COMPLETED"
        task.current_stage = None
        task.current_note = None
        task.finished_at = now_cn()
        task.resume_state = None  # 任务完结，断点失效
        db.commit()
        record_schedule_success(db, task)
        log(db, task.id, "INFO", "completed")
    except ExecutionStopped:
        db.rollback()
        finish_stop_if_requested(db, task_id, run_token)
    except ExecutionSuperseded:
        db.rollback()
    except (AuthenticationRequired, CrawlHalted) as exc:
        task = db.get(CrawlTask, task_id)
        task.status = "PAUSED"
        task.error_message = str(exc)
        # 修复(2026-09-01 P2 #3b): 显式清空 current_stage/current_note，
        # 避免前端轮询时误读 RUNNING 阶段的旧 stage 字符串。
        task.current_stage = "账号全失效"
        task.current_note = None
        db.commit()
        record_schedule_failure(db, task)
        log(db, task.id, "ERROR", str(exc))
        # 未登录（whoami 超时归类）、安全验证与连续失败熔断都需要用户在浏览器里
        # 检查并完成扫码/验证，自动打开登录页（走当前账号 adapter 的绑定 profile）；
        # 2026-09-12（spec account-profile-binding §4）：严禁 open_xhs_login（系统默认
        # Chrome 与账号实例无关，用户登录了也影响不到任务账号）
        # 注意：必须在 _safe_cleanup_task_resources 之前调用——否则 close_session
        # 之后用已关闭 session 打开登录页会失败。
        page_kind = "验证页面" if isinstance(exc, VerificationRequired) else "登录页面，请完成扫码后点击「继续抓取」"
        try:
            if open_account_login(adapter, settings, log_sink=lambda m: log(db, task.id, "WARNING", m)):
                log(db, task.id, "INFO", f"已自动打开账号 {adapter.session} 的小红书{page_kind}")
            else:
                log(db, task.id, "WARNING", f"自动打开账号 {adapter.session} 登录页失败，请从仪表盘手动打开")
        except Exception as launch_exc:
            log(db, task.id, "WARNING", f"自动打开登录页失败：{launch_exc}")
    except Exception as exc:
        db.rollback()
        task = db.get(CrawlTask, task_id)
        task.status = "FAILED"
        task.error_message = str(exc)
        task.current_stage = None
        db.commit()
        record_schedule_failure(db, task)
        log(db, task.id, "ERROR", str(exc))
    finally:
        # 任务级清理（关 tab + 关 Chrome 实例）必须放到 finally 才能覆盖：
        # - for 循环内部的 return 早退（line 532/638/641/722/725/772/778/792）
        # - ExecutionStopped/Superseded 路径的 return（line 638/641 等）
        # - 5 个 except 分支
        # 进程级 ChromePool 仍由 atexit 兜底 release_all；任务级 release 仅做
        # 释放 → 下次同账号任务用 chrome_pool.acquire(session_name) 复用。
        # spec: docs/superpowers/specs/2026-09-01-crawl-task-end-cleanup-tab-chrome.md
        try:
            reason = "FINALLY"
            try:
                current = db.get(CrawlTask, task_id)
                if current is not None:
                    # 映射到具体 reason（便于 WARNING 日志可读）
                    reason_map = {
                        "COMPLETED": "COMPLETED",
                        "COMPLETED_WITH_ERRORS": "COMPLETED_WITH_ERRORS",
                        "PAUSED": "PAUSED",
                        "FAILED": "FAILED",
                        "RUNNING": "STOPPED_OR_SUPERSEDED",  # finally 时仍 RUNNING → for-loop return 早退
                    }
                    reason = reason_map.get(current.status, "FINALLY")
            except Exception:
                # db 状态不可读也照常清理
                pass
            _safe_cleanup_task_resources(
                db, task_id, reason, adapter, accounts, chrome_pool,
            )
        except Exception as cleanup_exc:
            logger.warning("任务级资源清理异常（忽略）: %s", cleanup_exc)
        db.close()


def _safe_cleanup_task_resources(
    db,
    task_id: int,
    reason: str,
    adapter,
    accounts: list,
    chrome_pool,
) -> None:
    """任务结束时安全释放临时资源：关 tab + 关 Chrome 实例。

    任何失败仅 WARNING,不抛错（不影响 task 状态记录）。

    调用位置：_run_crawl_body 的 5 种结束分支（COMPLETED / ExecutionStopped /
    ExecutionSuperseded / PAUSED / FAILED）末尾。

    Args:
        db: 当前 Session（用于 log）
        task_id: 任务 ID
        reason: 结束原因(用于 WARNING 文案)
        adapter: 当前 OpenCLIAdapter(可能为 None,如任务在初始化阶段失败)
        accounts: 当前账号列表(可能含 SimpleNamespace fallback)；用于取 session_name
        chrome_pool: ChromePool 全局单例(可能为 None=默认 session/无账号配置)

    说明:cookie 与 login 态由 opencli 管控,Chrome 实例关掉时 user-data-dir 持久化;
    下次同账号任务重启 Chrome 实例无需重新登录(用户 2026-09-01 确认)。
    spec: docs/superpowers/specs/2026-09-01-crawl-task-end-cleanup-tab-chrome.md
    """
    if adapter is not None:
        try:
            closed = adapter.close_session()
            if closed:
                log(db, task_id, "INFO", f"任务结束清理：已关闭 {closed} 个残留标签页")
        except Exception as exc:
            log(db, task_id, "WARNING", f"adapter.close_session 失败（{reason}）：{exc}")
    if chrome_pool is not None and accounts:
        # 取当前账号的 session_name（取 accounts[0] —— 启动 adapter 用的是主账号；
        # 任务中途切账号时 adapter 已切到 accounts[account_index]，但 release 用
        # accounts[0] 主账号的 session_name 即可——chrome_pool.release 不区分账号）
        # 实际更准确的方式：记录最近一次 chrome_pool.acquire 用的 session_name。
        # chrome_pool 用 session_name 作 key（dict），不释放就泄漏；这里 release
        # 所有已 acquire 的账号更彻底。
        for acc in accounts:
            session_name = getattr(acc, "session_name", None)
            if not session_name:
                continue
            try:
                chrome_pool.release(session_name)
            except Exception as exc:
                log(db, task_id, "WARNING", f"chrome_pool.release({session_name}) 失败（{reason}）：{exc}")
