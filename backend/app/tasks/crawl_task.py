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

import hashlib
from datetime import datetime, timedelta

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
from app.services.composite_adapter import make_composite_adapter
from app.services import profile_binding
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
    resume_search_results,
    throttled_search,
)
from app.tasks.crawl.account_failover import AccountFailoverProxy

# Celery 实例
from app.tasks.celery_app import celery_app

# 其他 imports（任务主体用）
from app.models.schedule import ScheduledCrawl
from app.models.task import CrawlTask, TaskLog
from app.services.crawler import AuthenticationRequired, CrawlHalted, VerificationRequired
from app.services.schedule_service import record_schedule_failure, record_schedule_success
from app.services.adapter_failover import AdapterAllFailed, run_with_adapter_failover
from app.services.chrome_pool import ChromeLaunchError
from app.services.engagement_filter import passes_min_engagement
from app.services.note_identity import extract_platform_note_id
from app.services.pipeline import run_stage
from app.services.rate_backoff import build_backoff
from app.services.search_rate_limit import SearchRateLimiter
from app.services.opencli_failover import AllAccountsFailed, run_with_failover  # noqa: F401  (TODO#52 导入占位，供外部 monkeypatch/测试引用)
from app.services.xhs_api_client import XhsAccountRateLimited


logger = logging.getLogger(__name__)


def _safe_profile_alias(account, alias: str | None) -> str | None:
    """该账号注入 opencli ``--profile`` 的安全值。

    2026-11-10 根因修复（用户实测「定时任务打开了我日常用的默认 Chrome」）：

    opencli 的**默认 profile**（``defaultContextId``，通常是用户日常那个 Chrome）
    绝不能被账号绑定 —— 绑上去会 ① 串号（多个账号共用一个 profile）
    ② opencli 在 CDP 不可达时**静默回退**到默认 profile
    （实测：账号绑 jjm94buu + 全局死端点 ``OPENCLI_CDP_ENDPOINT=9222``
    → 每次任务都把用户日常 Chrome 拉起来）。

    → 绑在默认 profile 上时返回 ``None``，让适配器改走 ``cdp_endpoint`` 直连
      ChromePool 里该账号**专属**的 Chrome 实例（已验证带登录态）。

    ⚠️ 判据只能是「绑定的 profile 是不是默认 profile」，**不能**用
       「chrome_pool 是否为 None」—— chrome_pool 只要有任一账号配了 cdp_port
       就是非 None，而每个账号应按**自己**的绑定来决定。
    """
    if alias and alias == profile_binding.opencli_default_profile():
        logger.warning(
            "账号 %r 绑的是 opencli 默认 profile（%s）→ 不注入 --profile，"
            "改走 CDP 直连（避免静默回退到用户日常 Chrome）",
            getattr(account, "name", "?"), alias,
        )
        return None
    return alias


def _passes_min_engagement(
    note_like: int | None,
    note_collect: int | None,
    min_likes: int,
    min_favorites: int,
) -> bool:
    """min engagement 过滤判定（转发到单一事实源 services/engagement_filter）。

    2026-11-10：判定逻辑抽到 services/engagement_filter.py，供
    tasks/crawl/notes.py 的前置过滤与此处共用，避免两处口径漂移。
    """
    return passes_min_engagement(note_like, note_collect, min_likes, min_favorites)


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


@celery_app.task(name="app.tasks.crawl_task.recover_orphan_tasks")
def recover_orphan_tasks(timeout_seconds: float | None = None) -> int:
    """每 60s 由 beat 触发（**worker 进程内**）：捡起被标记的孤儿任务续跑。

    为什么恢复动作必须在 worker 进程内做（2026-11-12 实测）：
        filesystem broker 下，从**其他进程**（如 API 进程）投递的消息会被 worker
        消费掉却**不执行**——消息文件 250ms 内从队列消失，worker 日志里没有对应的
        "received" 记录；同一时刻 beat 投递的任务却 100% 正常执行。
        → 跨进程投递不可靠，续跑动作必须由 worker 自己发起。

    流程：
        1. API 进程的 watchdog 把孤儿任务置 PENDING 并打 ``orphan_pending_resume`` 标记；
        2. 本任务（worker 内）扫描带该标记的 PENDING 任务，同步执行 ``run_crawl.apply``；
        3. run_token 不变 → 断点续跑复用已下载笔记，不重复下载。

    返回本次续跑的任务数（便于 beat 日志观测）。
    """
    from app.services.orphan_watchdog import (
        clear_pending_resume_flag,
        find_pending_resume_tasks,
    )

    settings = get_settings()
    if timeout_seconds is None:
        timeout_seconds = settings.orphan_task_timeout_seconds

    pending = find_pending_resume_tasks()
    if not pending:
        return 0

    from app.tasks.crawl_task import run_crawl as _run_crawl

    resumed = 0
    for task_id, run_token in pending:
        try:
            # 先清标记再执行：避免执行期间被下一轮重复捞起
            clear_pending_resume_flag(task_id)
            _run_crawl.apply(args=(task_id, run_token))
            resumed += 1
            logger.info("recover_orphan_tasks: task id=%s 已续跑", task_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("recover_orphan_tasks: task id=%s 续跑失败: %s", task_id, exc)
    return resumed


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


@celery_app.task(name="app.tasks.crawl_task.recover_stale_paused_tasks")
def recover_stale_paused_tasks() -> int:
    """每 10 分钟由 beat 触发：把停滞超时的 PAUSED 任务置 FAILED，释放调度槽位。

    2026-11-10 新增（真实故障修复）：
    ``crawl_tasks`` 上有 partial unique index ``ux_crawl_tasks_active_per_schedule``，
    把 ``status IN ('PENDING','RUNNING','STOP_REQUESTED','PAUSED')`` 的定时任务
    按 schedule_id 唯一化。PAUSED 语义是「等用户扫码」，若用户一直没点
    「继续抓取」，该任务会**永久占着槽位**，导致该 schedule 之后所有定时触发
    都被唯一约束静默挡掉（`scheduled_dispatch` 里只留一行 WARNING）。

    实测：3 条 2026-08 的僵死 PAUSED 让 3 个定时任务从 8/22 起再没触发过。

    本 task 周期性把停滞超过阈值（默认 24h）的 **scheduled** PAUSED 任务
    置为 FAILED 并写 ERROR 日志，保留全部历史数据。
    手动任务的 PAUSED 不清理（那是有意保留的现场）。
    """
    from app.services.paused_recovery import recover_stale_paused_tasks as _recover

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
def _schedule_fire_time(schedule: ScheduledCrawl, day, jitter_enabled: bool) -> datetime:
    """计算 schedule 在某天的实际触发时刻。

    抖动（SCHEDULE_JITTER_ENABLED=True 时）：设定时间 + 0~14 分钟确定性偏移，
    由 md5(schedule.id:日期) 派生 —— 同一天内固定（slot 幂等键稳定），
    跨天变化（每天触发时刻不同，避免「每天同一分同一秒」的机器人作息）。
    抖动不跨天：23:45 之后设定的任务越界时收敛到当天 23:59。
    """
    base = datetime(day.year, day.month, day.day, schedule.hour, schedule.minute, tzinfo=_DISPATCH_TZ)
    if not jitter_enabled:
        return base
    digest = hashlib.md5(f"{schedule.id}:{day.isoformat()}".encode()).hexdigest()
    jitter = int(digest[:8], 16) % 15
    fire = base + timedelta(minutes=jitter)
    if fire.date() != day:
        fire = base.replace(hour=23, minute=59)
    return fire


def scheduled_dispatch(now=None) -> None:
    """每分钟由 beat 触发：匹配到点的 enabled 定时任务并创建抓取任务。

    - slot 幂等：last_fired_slot == 当前触发 slot 则跳过（防 beat 重启/重复 tick 重发）；
    - 触发抖动：实际触发时刻 = 设定时间 + 确定性 0~14 分钟偏移（见 _schedule_fire_time）；
    - 单任务约束：已有 PENDING/RUNNING/STOP_REQUESTED 任务时跳过本次触发
      （保守语义：定时任务不打断人工任务，与手动 crawl 的"顶替"语义刻意不同）。
    - v0.7.0+2 (spec §2) 新增 schedule 级 busy 校验:同一 schedule 已有任何活跃任务 → 跳过
      (避免 #1+#2 同分钟双发);partial unique index 0028 是 DB 层兜底。
    """
    now = (now or datetime.now(_DISPATCH_TZ)).astimezone(_DISPATCH_TZ)
    jitter_enabled = bool(get_settings().schedule_jitter_enabled)
    db = SessionLocal()
    try:
        # day_of_week == 8 表示"每天触发"，跳过星期匹配。
        # 触发时刻带抖动 → 不能按 hour/minute 精确过滤，拉出当天候选后逐条算 fire_time。
        candidates = db.scalars(
            select(ScheduledCrawl).where(
                ScheduledCrawl.enabled.is_(True),
                (
                    (ScheduledCrawl.day_of_week == 8)
                    | (ScheduledCrawl.day_of_week == now.isoweekday())
                ),
            )
        ).all()
        schedules: list[tuple[ScheduledCrawl, str]] = []
        for s in candidates:
            fire = _schedule_fire_time(s, now.date(), jitter_enabled)
            if fire <= now < fire + timedelta(minutes=1):
                schedules.append((s, fire.strftime("%Y-%m-%dT%H:%M")))
        if not schedules:
            return
        busy = db.scalar(
            select(func.count()).select_from(CrawlTask).where(CrawlTask.status.in_(_BUSY_STATUSES))
        )
        for schedule, slot in schedules:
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
                # 2026-11-10：必须带上 blogger_group_ids。
                # 原先只放展开后的 blogger_ids，导致 resolve_crawl_scope 算组阈值时
                # 博主组维度恒为 0 → 博主组配置的 min_likes/min_favorites 在定时任务里完全失效。
                # blogger_ids（展开后的具体博主）与 blogger_group_ids（组 ID，用于取组阈值）并存。
                "blogger_group_ids": schedule.blogger_group_ids or [],
                "schedule_id": schedule.id,
                "schedule_name": schedule.name,
                "fired_slot": slot,
                # 2026-11-26：定时任务平台字段透传。run_crawl 读 task.params.platform
                # 过滤账号（crawl_task.py:586-587）。此前 ScheduledCrawl 没有 platform
                # 字段 → 抖音账号即使配好也无法被定时任务使用。
                "platform": getattr(schedule, "platform", None) or "xhs",
            }
            if schedule.recent_filter:
                params["recent_filter"] = schedule.recent_filter
            if schedule.min_likes:
                params["min_likes"] = schedule.min_likes
            if schedule.min_favorites:
                params["min_favorites"] = schedule.min_favorites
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
                # 2026-11-10：同 scheduled_dispatch，带上组 ID 才能算组阈值
                "blogger_group_ids": s.blogger_group_ids or [],
                "schedule_id": s.id,
                "schedule_name": s.name,
                "fired_slot": s.last_fired_slot or datetime.now(_DISPATCH_TZ).strftime("%Y-%m-%dT%H:%M"),
                "restart_after_failure": True,
            }
            if s.recent_filter:
                params["recent_filter"] = s.recent_filter
            if s.min_likes:
                params["min_likes"] = s.min_likes
            if s.min_favorites:
                params["min_favorites"] = s.min_favorites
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
    # 2026-11-09 护栏：SystemExit / KeyboardInterrupt 等 BaseException 不被
    # `except Exception` 捕获，会**直接杀死 celery worker 进程**（Celery 随后报
    # "cannot unpack non-iterable ExceptionInfo object"，真实原因被掩盖）。
    # 这里统一兜住 → 任务标记 FAILED，worker 存活可继续处理下一个任务。
    try:
        return _run_crawl_impl(self, task_id, run_token)
    except SystemExit as exc:
        _fail_task_safely(task_id, f"任务被 SystemExit 中断（code={exc.code}）：{exc}")
        raise


def _fail_task_safely(task_id: int, message: str) -> None:
    """把任务标记为 FAILED（独立 Session，不复用可能已损坏的连接）。"""
    try:
        session = SessionLocal()
        try:
            task = session.get(CrawlTask, task_id)
            if task is not None and task.status not in ("STOPPED", "FAILED"):
                task.status = "FAILED"
                task.error_message = message[:500]
                session.commit()
        finally:
            session.close()
    except Exception:  # noqa: BLE001 - 兜底路径不能再抛
        logging.getLogger(__name__).error("标记任务 %s 失败时出错", task_id)


def _run_crawl_impl(self, task_id: int, run_token=None) -> None:
    """run_crawl 的真实实现（由 run_crawl 的护栏包裹）。"""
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

    # 2026-11-12：启动心跳线程 —— 判定「RUNNING 但实际无人执行」的孤儿任务。
    # 必须独立线程：主线程卡在 PaddleOCR / MiniMax HTTP / opencli 子进程时
    # 不会调用任何钩子，但心跳照常写 DB，watchdog 才能区分「真在跑」与「孤儿」。
    from app.services.orphan_watchdog import HeartbeatThread

    heartbeat = HeartbeatThread(
        task_id,
        run_token,
        interval_seconds=get_settings().orphan_heartbeat_interval_seconds,
        # 从任务自身的 Session 派生 → 心跳与任务写同一个库
        session_factory=HeartbeatThread.factory_from_session(db),
    )
    heartbeat.start()
    try:
        with stop_event_scope(watchdog.stop_event):
            _run_crawl_body(task_id, run_token, db, watchdog.stop_event)
    finally:
        heartbeat.stop(timeout=2.0)
        # 执行结束 → 清掉心跳行（任务已不是 RUNNING，留着只会积压脏数据）
        from app.services.orphan_watchdog import clear_heartbeat

        clear_heartbeat(task_id, session_factory=HeartbeatThread.factory_from_session(db))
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
    # 2026-11-05 抖音扩充：按任务 params.platform 过滤账号（默认 xhs 向后兼容）
    task_platform = (task.params.get("platform") or "xhs").strip().lower()
    accounts = [a for a in accounts if getattr(a, "platform", "xhs") == task_platform]
    if not accounts:
        message = f"没有已启用的 {'抖音' if task_platform == 'douyin' else '小红书'} 账号（platform={task_platform}），请先在配置中心新增"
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
    # ChromePool 接管时（账号配了 cdp_port）：profile_alias 必须置 None，
    # 让 opencli 经 cdp_endpoint 直接驱动 ChromePool 的 Chrome（已验证 9223/9224 均带登录态），
    # 而非经 ``--profile <默认 profile>`` 静默拉起默认 profile 的 Chrome
    # （2026-11-10 根因修复：之前 account.profile=jjm94buu 恰是 opencli 默认 profile，
    #   adapter 带 ``--profile jjm94buu`` + 全局死端点 OPENCLI_CDP_ENDPOINT=9222
    #   → opencli 静默回退默认 profile Chrome，用户实测每次都开进默认 Chrome）。
    #
    default_profile_alias = account_profile_alias(accounts[0])
    # 绑的是 opencli 默认 profile → 不注入 --profile，改走 CDP 直连
    default_profile_alias = _safe_profile_alias(accounts[0], default_profile_alias)
    # 2026-11-05 平台路由：douyin 走 DouyinAdapter（opencli douyin 命令族，单通道），
    # xhs 走组合适配器（API 优先 → OpenCLI 兜底）。
    if task_platform == "douyin":
        from app.services.douyin_adapter import DouyinAdapter

        adapter = DouyinAdapter(
            settings,
            session=accounts[0].session_name,
            cdp_endpoint=_resolve_cdp_endpoint_for_account(accounts[0], chrome_pool),
            profile_alias=default_profile_alias,
        )
    else:
        # 2026-11-05 API-first 改造：统一走组合适配器（API 优先 → OpenCLI 兜底）。
        # api_first_enabled=False 时组合层直接透传 OpenCLI（行为与旧版一致）。
        adapter = make_composite_adapter(
            settings,
            opencli_adapter_cls=OpenCLIAdapter,  # 从本模块命名空间取，保持测试 monkeypatch 兼容
            session=accounts[0].session_name,
            cdp_endpoint=_resolve_cdp_endpoint_for_account(accounts[0], chrome_pool),
            profile_alias=default_profile_alias,
        )
    # 注册 task_id 到 adapter 让 run() 自动绑定 PID（如果 adapter 支持）
        # 下载阶段频次控制（2026-11-09）：搜索阶段有节流，下载阶段原先没有 →
        # 连续高频请求把账号打到小红书降权（code=-104 / SECURITY_BLOCK）。
        from app.services.download_rate_limit import build_limiter
        # 2026-11-10：账号级自适应退避。搜索间隔与下载间隔共用同一个退避表
        #   —— 被风控的账号，搜索和下载都要一起放慢；换账号时重置。
        backoff = build_backoff(settings)
        download_limiter = build_limiter(settings, backoff=backoff)
        # 2026-11-19：全局出站节拍器（进程级单例）。
        # API 通道与 DOM 通道共享同一条速率线 —— 这是堵住「多账号叠加」
        # 与「双通道并行翻倍」两个漏口的关键。
        # 每个任务开始时重置时间线，避免上一任务的尾迹影响本任务首请求。
        from app.services.global_request_pacer import configure_pacer, reset_pacer
        configure_pacer(
            min_interval=settings.global_pacer_min_interval_seconds,
            max_interval=settings.global_pacer_max_interval_seconds,
            jitter=settings.global_pacer_jitter_seconds,
            backoff=backoff,
        )
        reset_pacer()

        def _threadsafe_assert_active(task_id: int, run_token: str, stop_event) -> None:
            """线程安全地校验任务仍在执行。

            2026-11-09 修复：execution_guard 会被**后台 DOM 线程**调用，若沿用主线程的
            SQLAlchemy Session（assert_execution_active(db, ...) → db.execute(...)），
            sqlite 会报 "bad parameter or other API misuse"（跨线程复用连接）。
            改为在调用线程内新建独立 Session 查询。
            """
            session = SessionLocal()
            try:
                assert_execution_active(session, task_id, run_token, stop_event)
            finally:
                try:
                    session.close()
                except Exception:  # noqa: BLE001
                    pass
        def _threadsafe_log(task_id: int, message: str) -> None:
            """线程安全地写任务告警日志。

            2026-11-07 修复：warning_sink 会被**后台 DOM 线程**调用，若沿用主线程的
            SQLAlchemy Session（log(db, ...) → db.commit()），会出现跨线程共享连接：
            sqlite 报 "This session is in 'prepared' state" /
            "bad parameter or other API misuse"（现场：任务58 期间反复出现）。
            改为在调用线程内新建独立 Session，用完即关。
            """
            session = SessionLocal()
            try:
                log(session, task_id, "WARNING", message)
            except Exception:  # noqa: BLE001 - 日志失败不能影响主流程
                logging.getLogger(__name__).warning(message)
            finally:
                try:
                    session.close()
                except Exception:  # noqa: BLE001
                    pass
    if hasattr(adapter, "bind_task"):
        adapter.bind_task(
            task.id,
            run_token,
            execution_guard=lambda: _threadsafe_assert_active(task.id, run_token, stop_event),
            warning_sink=lambda message: _threadsafe_log(task.id, message),
        )
    try:
        if task.started_at is None:
            task.started_at = now_cn()
        db.commit()
        log(db, task.id, "INFO", f"登录预检：检查 {'抖音' if task_platform == 'douyin' else '小红书'} 登录状态")
        preflight = adapter.check_login()
        # 2026-11-06 抖音：whoami 可能成功返回 {"logged_in": False}（不抛异常），
        # 必须检查返回值，否则未登录任务会误报「预检通过」继续跑空结果。
        if isinstance(preflight, dict) and preflight.get("logged_in") is False:
            raise AuthenticationRequired(
                f"{'抖音' if task_platform == 'douyin' else '小红书'} 未登录（check_login 返回 logged_in=False）"
            )
        log(db, task.id, "INFO", "登录预检通过")
        results: list = []
        discovery_failures = 0
        consecutive_failures = 0

        rate_limiter = SearchRateLimiter(
            settings.search_interval_min,
            settings.search_interval_max,
            backoff=backoff,
        )

        # ── 搜索阶段账号 failover（2026-11-10 新增）─────────────────────
        # 背景：搜索阶段此前**没有**任何 failover —— 461 / 验证码 / -104 一旦发生，
        # 异常直接冒泡到 run_crawl 顶层 → 任务 PAUSED（2026-11-10 任务 #60 现场）。
        # 现在搜索阶段也走账号链：命中账号级风控 → 切下一个账号重试当前关键词/博主。
        #
        # 关键：切换成功后必须把**全局 adapter / account_index** 一并更新，
        # 否则搜索用账号 B、下载又退回账号 A（等于白切）。
        def _make_adapter_for_account(account):
            """按账号构造 adapter（平台路由与初始 adapter 保持一致）。"""
            profile_alias = _safe_profile_alias(account, account_profile_alias(account))
            cdp_endpoint = _resolve_cdp_endpoint_for_account(account, chrome_pool)
            if task_platform == "douyin":
                from app.services.douyin_adapter import DouyinAdapter

                return DouyinAdapter(
                    settings,
                    session=account.session_name,
                    cdp_endpoint=cdp_endpoint,
                    profile_alias=profile_alias,
                )
            return make_composite_adapter(
                settings,
                opencli_adapter_cls=OpenCLIAdapter,  # 从本模块命名空间取，保持测试 monkeypatch 兼容
                session=account.session_name,
                cdp_endpoint=cdp_endpoint,
                profile_alias=profile_alias,
            )

        def _bind_task_to_adapter(new_adapter):
            if hasattr(new_adapter, "bind_task"):
                new_adapter.bind_task(
                    task.id,
                    run_token,
                    execution_guard=lambda: _threadsafe_assert_active(task.id, run_token, stop_event),
                    warning_sink=lambda message: _threadsafe_log(task.id, message),
                )

        def _on_search_account_switched(new_adapter, new_index):
            """搜索阶段切号成功 → 同步全局 adapter / account_index。"""
            nonlocal adapter, account_index
            adapter = new_adapter
            account_index = new_index
            # 换账号 = 新账号新 cookie → 该账号的退避倍率重置回基准
            backoff.reset(accounts[new_index].session_name)

        def _on_search_account_blocked(blocked_account):
            """搜索阶段命中账号级风控 → 该账号退避倍率上调。"""
            backoff.record_block(getattr(blocked_account, "session_name", "default"))

        search_adapter = AccountFailoverProxy(
            inner=adapter,
            accounts=accounts,
            account_index=account_index,
            settings=settings,
            db=db,
            task=task,
            platform=task_platform,
            make_adapter=_make_adapter_for_account,
            bind_task=_bind_task_to_adapter,
            on_switched=_on_search_account_switched,
            chrome_pool=chrome_pool,
            open_login=lambda ad, acc: open_account_login(
                ad, settings, log_sink=lambda m: log(db, task.id, "WARNING", m), platform=task_platform
            ),
            wait_login=lambda ad, acc: wait_for_login(ad, settings),
            log_sink=lambda level, msg: log(db, task.id, level, msg),
            on_account_blocked=_on_search_account_blocked,
        )

        def _run_throttled_search(query: str, recent: str):
            # 用 search_adapter（failover 代理）而非裸 adapter —— 否则搜索阶段
            # 的风控异常会绕过 failover 直接冒泡成 PAUSED。
            return throttled_search(
                db, settings, task, search_adapter, query, recent, run_token, rate_limiter
            )

        # 断点续跑：resume_state 有效且搜索已完成 → 跳过搜索阶段（spec: 2026-09-12-crawl-resume-checkpoint §2.2）
        resumed = resume_search_results(task)
        if resumed is not None:
            results = resumed
            discovery_failures = 0
            resume_state = task.resume_state if isinstance(task.resume_state, dict) else {}
            log(
                db, task.id, "INFO",
                f"断点续跑：跳过搜索阶段，恢复 {len(results)} 篇结果"
                f"（已完成发现 {len(resume_state.get('bloggers') or [])} 个博主 / {len(resume_state.get('keywords') or [])} 个关键词）",
            )
        else:
            # 传 search_adapter（failover 代理）而非裸 adapter：
            #   - blogger_notes 走代理 → 博主发现阶段的风控也能切账号
            #   - 关键词搜索走 _run_throttled_search → 内部用 search_adapter
            results, discovery_failures = _collect_crawl_results(
                db, settings, task, search_adapter, _run_throttled_search, run_token,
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

        def reset_adapter_session(current_adapter, reason: str):
            """强制重建 CDP 连接，释放 Chrome profile 状态。失败仅 WARNING，不中断任务。"""
            try:
                current_adapter.close_session()
            except Exception as exc:
                log(db, task.id, "WARNING", f"adapter.close_session 失败（{reason}，忽略继续）：{exc}")
            new_adapter = make_composite_adapter(
                settings,
                opencli_adapter_cls=OpenCLIAdapter,  # 从本模块命名空间取，保持测试 monkeypatch 兼容
                session=accounts[account_index].session_name,
                cdp_endpoint=_resolve_cdp_endpoint_for_account(accounts[account_index], chrome_pool),
                # 2026-11-10：ChromePool 接管时 profile_alias 置 None（与主 adapter 一致），
                # 避免重建 adapter 时重新带 --profile <默认 profile> 拉起默认 Chrome
                profile_alias=_safe_profile_alias(accounts[account_index], account_profile_alias(accounts[account_index])),
            )
            if hasattr(new_adapter, "bind_task"):
                new_adapter.bind_task(
                    task.id,
                    run_token,
                    execution_guard=lambda: _threadsafe_assert_active(task.id, run_token, stop_event),
                    warning_sink=lambda message: _threadsafe_log(task.id, message),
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

        # 阶段 1：逐篇下载详情 + 图片（串行，opencli 不支持并发）
        # 2026-11-10 流式 OCR：每累积 ocr_stream_batch_size 篇就流式 OCR 一批，
        # 与下一批下载时间重叠（OCR 在 DB/CPU 侧，下载在网络侧），缩短总时长。
        staged_notes: list = []
        ocr_stream_index = 0  # 下一个待流式 OCR 的 staged_notes 下标
        ocr_stream_batch = max(0, int(getattr(settings, "ocr_stream_batch_size", 0) or 0))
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
                    rate_limiter=download_limiter,
                    account_key=getattr(accounts[account_index], "session_name", "default") if accounts else "default",
                    # 2026-11-10：阈值前置到「详情之后、图片之前」，不达标不下图
                    min_likes=scope.min_likes,
                    min_favorites=scope.min_favorites,
                )
                if staged is not None:
                    # 2026-11-10: 下载成功 → 该账号退避倍率回落（连续成功 recover_after 次归 1.0）
                    backoff.record_success(
                        getattr(accounts[account_index], "session_name", "default")
                        if accounts else "default"
                    )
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
                                    rate_limiter=download_limiter,
                                    account_key=getattr(accounts[account_index], "session_name", "default") if accounts else "default",
                                    min_likes=scope.min_likes,
                                    min_favorites=scope.min_favorites,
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
                        adapter = make_composite_adapter(
                            settings,
                            opencli_adapter_cls=OpenCLIAdapter,  # 从本模块命名空间取，保持测试 monkeypatch 兼容
                            session=accounts[account_index].session_name,
                            cdp_endpoint=_resolve_cdp_endpoint_for_account(accounts[account_index], chrome_pool),
                            # 2026-11-10：ChromePool 接管时 profile_alias 置 None（与主 adapter 一致），
                            # 避免账号轮换重建 adapter 时重新带 --profile <默认 profile> 拉起默认 Chrome
                            profile_alias=_safe_profile_alias(accounts[account_index], account_profile_alias(accounts[account_index])),
                        )
                        if hasattr(adapter, "bind_task"):
                            adapter.bind_task(
                                task.id,
                                run_token,
                                execution_guard=lambda: _threadsafe_assert_active(task.id, run_token, stop_event),
                                warning_sink=lambda message: _threadsafe_log(task.id, message),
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
            except (AuthenticationRequired, VerificationRequired, XhsAccountRateLimited) as exc:
                # 当前账号失效（未登录/扫码超时/风控验证/被限权 -104）：
                # ① 主动登出失效账号（清 cookie）+ 释放其 Chrome 实例
                # ② run_with_adapter_failover 链式探测：primary=失效账号本身（重给一次
                #    扫码/重试机会）→ 其后所有账号；未登录的自动打开登录页并同步等待扫码
                # ③ 首个登录成功的账号重试当前笔记一次；全部失败 → CrawlHalted(PAUSED)
                # spec: docs/superpowers/specs/2026-09-01-crawl-task-failover-integration-design.md
                db.rollback()
                cleanup_incomplete_note(db, entry[1]["url"])
                # 2026-11-10: 账号级风控 → 该账号退避倍率上调（下次请求间隔被放大）
                backoff.record_block(
                    getattr(accounts[account_index], "session_name", "default")
                    if accounts else "default"
                )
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
                    return make_composite_adapter(
                        settings,
                        opencli_adapter_cls=OpenCLIAdapter,  # 从本模块命名空间取，保持测试 monkeypatch 兼容
                        session=account.session_name,
                        cdp_endpoint=_resolve_cdp_endpoint_for_account(account, chrome_pool),
                        # 2026-11-10：ChromePool 接管时 profile_alias 置 None（与主 adapter 一致），
                        # 否则 failover 重建 adapter 会带 --profile <默认 profile> 拉起默认 Chrome
                        profile_alias=_safe_profile_alias(account, account_profile_alias(account)),
                    )

                def _failover_bind_task(new_adapter):
                    if hasattr(new_adapter, "bind_task"):
                        new_adapter.bind_task(
                            task.id,
                            run_token,
                            execution_guard=lambda: _threadsafe_assert_active(task.id, run_token, stop_event),
                            warning_sink=lambda message: _threadsafe_log(task.id, message),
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
                            open_account_login(new_adapter, settings, platform=task_platform)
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
                            rate_limiter=download_limiter,
                            account_key=getattr(account, "session_name", "default"),
                        )
                    except (AuthenticationRequired, VerificationRequired, XhsAccountRateLimited) as retry_exc:
                        # 该账号登录后仍失效（或被限权）→ 链式试下一个账号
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
                    # 2026-11-10: 换账号 = 新 cookie → 该账号退避倍率重置
                    backoff.reset(used_account.session_name)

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

            # ─── 流式 OCR（2026-11-10）：每累积一批就把「已下载未 OCR」的流式处理掉 ───
            # 与下一批下载时间重叠（OCR 走 DB/CPU，下载走网络），缩短总时长。
            # PaddleOCR 引擎内部有 _infer_lock 保证串行安全；逐篇间响应停止请求。
            # 单篇 OCR 失败不中断下载主流程（与阶段 1.5 的容错语义一致；
            # ocr_staged_note 内部已捕获单张图失败，这里兜住函数级异常）。
            if ocr_stream_batch > 0 and len(staged_notes) - ocr_stream_index >= ocr_stream_batch:
                while ocr_stream_index < len(staged_notes):
                    _staged = staged_notes[ocr_stream_index]
                    ocr_stream_index += 1
                    if getattr(_staged, "note", None) is None:
                        continue
                    if not getattr(_staged, "needs_ocr", True):
                        continue
                    try:
                        set_progress(db, task, run_token, "OCR", _staged.note.title)
                        assert_execution_active(db, task.id, run_token)
                        ocr_staged_note(db, task, _staged, settings)
                    except ExecutionStopped:
                        db.rollback()
                        finish_stop_if_requested(db, task.id, run_token)
                        return
                    except ExecutionSuperseded:
                        db.rollback()
                        return
                    except Exception as ocr_exc:  # noqa: BLE001 - 单篇流式 OCR 失败不拖垮下载
                        db.rollback()
                        log(db, task.id, "WARNING",
                            f"流式 OCR 单篇失败（下载继续，阶段 1.5 会重试）：{ocr_exc}")

        # 阶段 1.5：OCR 收尾（流式已消化前 ocr_stream_index 篇；这里只处理剩余 + 流式关闭时的全部）
        for staged in staged_notes[ocr_stream_index:] if ocr_stream_batch > 0 else staged_notes:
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
            if open_account_login(adapter, settings, log_sink=lambda m: log(db, task.id, "WARNING", m), platform=task_platform):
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
