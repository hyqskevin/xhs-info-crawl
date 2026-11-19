"""PAUSED 任务超时自动释放（2026-11-10 新增）。

背景（真实故障）：
    2026-08 有 3 条 ``type='scheduled'`` 的任务因小红书 SECURITY_BLOCK 进入 ``PAUSED``
    （等用户扫码）。用户一直没点「继续抓取」，于是它们**永久停留在 PAUSED**。

    而 DB 上有 partial unique index::

        CREATE UNIQUE INDEX ux_crawl_tasks_active_per_schedule
        ON crawl_tasks (json_extract(params, '$.schedule_id'))
        WHERE json_extract(params, '$.type') = 'scheduled'
          AND status IN ('PENDING','RUNNING','STOP_REQUESTED','PAUSED')

    → 这些僵死 PAUSED 任务**永久占着该 schedule 的活跃槽位**，
    后续所有定时触发都被唯一约束静默挡掉（``scheduled_dispatch`` 里表现为
    「唯一约束触发,跳过」），且日志里只有一行 WARNING，用户完全感知不到。

    实测：3 条 8 月的僵死 PAUSED 让「AI日报 / 宁波活动 / 演出」三个定时任务
    在 8/22 之后全部再没触发过。

修复：
    周期性扫描 ``PAUSED`` 且停滞超过阈值的任务（默认 24h），把它们置为 ``FAILED``，
    释放活跃槽位并写 ERROR 日志说明原因，用户在任务列表里仍能看到完整历史。

    注意：**不删数据**，只改状态；日志全部保留。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.timeutil import now_cn
from app.models.task import CrawlTask, TaskLog

logger = logging.getLogger(__name__)

# PAUSED 多久算「停滞」→ 默认 24 小时。
# 选 24h 的理由：正常扫码流程只需几分钟，24h 足够覆盖跨夜；再久就会像这次的
# 僵死任务一样永久阻塞调度。
DEFAULT_PAUSED_TIMEOUT_HOURS = 24.0

# 这些状态属于「活跃」，会占用 schedule 的唯一索引槽位
_ACTIVE_STATUSES = ("PENDING", "RUNNING", "STOP_REQUESTED", "PAUSED")


def recover_stale_paused_tasks(timeout_hours: float = DEFAULT_PAUSED_TIMEOUT_HOURS) -> int:
    """把停滞超过 ``timeout_hours`` 的 PAUSED 任务置为 FAILED，释放调度槽位。

    返回被处理的���务数（便于 beat 日志观测）。

    只处理 ``type='scheduled'`` 的任务——手动任务的 PAUSED 是用户有意保留的现场
    （等扫码后手动点「继续抓取」），不应被自动清理。
    """
    db = SessionLocal()
    try:
        cutoff = now_cn() - timedelta(hours=max(0.0, timeout_hours))
        # PAUSED 任务的「停滞起点」用 finished_at（PAUSED 时会被写入）或 created_at
        stale = db.scalars(
            select(CrawlTask).where(
                CrawlTask.status == "PAUSED",
                CrawlTask.type == "scheduled",
            )
        ).all()

        handled = 0
        for task in stale:
            anchor = task.finished_at or task.created_at
            if anchor is None:
                continue
            # created_at 可能是 naive datetime，统一比较
            if anchor > cutoff:
                continue
            task.status = "FAILED"
            task.current_stage = "PAUSED超时自动释放"
            task.current_note = None
            task.finished_at = now_cn()
            note = (
                f"任务在 PAUSED（等待扫码/验证）状态停滞超过 {timeout_hours:g} 小时，"
                "已自动置为 FAILED 以释放定时任务调度槽位。"
                "如需继续，请重新触发该定时任务。"
            )
            task.error_message = f"{task.error_message or ''} | {note}".strip(" |")
            db.add(TaskLog(
                task_id=task.id,
                level="ERROR",
                message=note,
                created_at=now_cn(),
            ))
            handled += 1
            logger.info(
                "recover_stale_paused_tasks: task id=%s 停滞超时已置 FAILED（schedule_id=%s）",
                task.id,
                (task.params or {}).get("schedule_id"),
            )
        if handled:
            db.commit()
        return handled
    except Exception as exc:  # noqa: BLE001 - 清理失败不应打断 beat
        logger.warning("recover_stale_paused_tasks 失败: %s", exc)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return 0
    finally:
        db.close()


def count_active_scheduled() -> int:
    """当前占用 schedule 活跃槽位的任务数（诊断用）。"""
    db = SessionLocal()
    try:
        from sqlalchemy import func

        return db.scalar(
            select(func.count()).select_from(CrawlTask).where(
                CrawlTask.status.in_(_ACTIVE_STATUSES),
            )
        ) or 0
    finally:
        db.close()
