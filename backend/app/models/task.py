from datetime import datetime

from app.core.timeutil import now_cn
from uuid import uuid4
from sqlalchemy import DateTime, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator
from app.core.database import Base


class LenientDateTime(TypeDecorator):
    """容错 DateTime：脏值（非 ISO 格式字符串）反序列化时退化为 None，不抛异常。

    2026-11-10 修复「定时任务日志全没了」：
    历史脏数据把 SQLite 的 SQL 函数名 ``CURRENT_TIMESTAMP`` 当字面量字符串写进了
    ``crawl_tasks.finished_at``（16 行，type='scheduled'，2026-08-20~22）。
    标准 ``DateTime`` 在反序列化时抛
    ``ValueError: Invalid isoformat string: 'CURRENT_TIMESTAMP'``
    → ``GET /tasks`` 整个接口 500 → 前端任务列表与日志全部为空。
    脏数据已清洗，但读取端必须容错：单行坏值不能拖垮整个列表/日志接口。

    实现要点：必须重写 ``result_processor``，而不是只写 ``process_result_value``。
    因为 TypeDecorator 的默认流程是「先跑 impl 的 result_processor（SQLite 的
    ``str_to_datetime``），再交给 ``process_result_value``」——坏值在前一步就抛了，
    根本到不了 ``process_result_value``。
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def result_processor(self, dialect, coltype):
        inner = super().result_processor(dialect, coltype)

        def _safe(value):
            if value is None:
                return None
            try:
                return inner(value)
            except (ValueError, TypeError, AttributeError):
                # 脏值（如 'CURRENT_TIMESTAMP'）→ None，不拖垮整个查询
                return None

        return _safe


class CrawlTask(Base):
    __tablename__ = "crawl_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), index=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    run_token: Mapped[str] = mapped_column(String(36), default=lambda: str(uuid4()), index=True)
    total_notes: Mapped[int] = mapped_column(Integer, default=0)
    downloaded_notes: Mapped[int] = mapped_column(Integer, default=0)
    ocr_notes: Mapped[int] = mapped_column(Integer, default=0)
    extracted_notes: Mapped[int] = mapped_column(Integer, default=0)
    success_notes: Mapped[int] = mapped_column(Integer, default=0)
    failed_notes: Mapped[int] = mapped_column(Integer, default=0)
    skipped_notes: Mapped[int] = mapped_column(Integer, default=0)
    skipped_activities: Mapped[int] = mapped_column(Integer, default=0)
    current_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    current_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    resume_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(LenientDateTime, default=lambda: now_cn())
    started_at: Mapped[datetime | None] = mapped_column(LenientDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(LenientDateTime, nullable=True)

class TaskLog(Base):
    __tablename__ = "task_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer, index=True)
    level: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(LenientDateTime, default=lambda: now_cn())


class CrawlTaskHeartbeat(Base):
    """抓取任务心跳表：判定「DB 显示 RUNNING 但实际无人执行」的孤儿任务。

    2026-11-12 新增（真实故障修复）：
        celery worker 被重启 / 崩溃时，在途任务被杀，但 DB 里的 ``crawl_tasks.status``
        仍是 ``RUNNING`` —— 系统没有任何回收机制，restart API 也只接受
        FAILED/STOPPED/STOP_REQUESTED/PAUSED，孤儿 RUNNING **既不能重启也不能恢复**，
        永久占着 schedule 的活跃槽位（partial unique index 0028）。

    判定孤儿的依据不是 broker（worker 被长任务独占时消息在队列里 ≠ 有人在跑），
    也不是 task_registry（只记 opencli 子进程，OCR/MiniMax 阻塞期没有子进程），
    而是**执行期心跳**：任务执行期间由独立守护线程周期写本表；
    ``RUNNING`` 且心跳超过阈值没更新 → 判定为孤儿。

    表结构：每个 task 一行（task_id 主键），``run_token`` 用于区分「同一 task 的不同执行」，
    ``beat_at`` 是最近一次心跳时间。
    """

    __tablename__ = "crawl_task_heartbeats"
    task_id: Mapped[int] = mapped_column(primary_key=True)
    run_token: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    beat_at: Mapped[datetime] = mapped_column(LenientDateTime, default=lambda: now_cn(), index=True)
    updated_at: Mapped[datetime] = mapped_column(LenientDateTime, default=lambda: now_cn())

