"""定时抓取任务模型。

- day_of_week 采用 ISO 1-7（1=周一），与 dispatcher 的 now.isoweekday() 对齐；
- keyword_group_ids / blogger_group_ids 为 JSON list[int]，两组至少选一（API 层校验）；
- recent_filter 为 NULL 时回退到城市配置（run_crawl 已有该回退）；
- last_fired_slot 记录最近一次触发的 "YYYY-MM-DDTHH:MM"，用于 beat 重复 tick / 重启幂等。

关联 spec: docs/superpowers/specs/2026-07-25-scheduled-crawls-and-dashboard-charts-design.md
"""
from datetime import datetime

from app.core.timeutil import now_cn

from sqlalchemy import JSON, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _now() -> datetime:
    return now_cn()


class ScheduledCrawl(Base):
    __tablename__ = "scheduled_crawls"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    enabled: Mapped[bool] = mapped_column(default=True)
    # 2026-11-26：定时任务平台字段（xhs / douyin），默认 xhs 向后兼容存量数据。
    # dispatcher 触发时把 schedule.platform 写入 task.params.platform，run_crawl
    # 据此过滤账号（crawl_task.py:586-587 已有该逻辑）。
    platform: Mapped[str] = mapped_column(String(16), default="xhs", server_default="xhs")
    day_of_week: Mapped[int] = mapped_column(Integer)  # ISO 1-7，1=周一
    hour: Mapped[int] = mapped_column(Integer)  # 0-23
    minute: Mapped[int] = mapped_column(Integer)  # 0-59
    city_code: Mapped[str] = mapped_column(String(32), index=True)
    keyword_group_ids: Mapped[list] = mapped_column(JSON, default=list)
    blogger_group_ids: Mapped[list] = mapped_column(JSON, default=list)
    recent_filter: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    # 任务级最低点赞/收藏阈值（2026-11-10，spec: schedule-min-engagement-design）
    # 0 = 不限（沿用组配置阈值）；>0 与组阈值取更严格者（max）后生效
    min_likes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    min_favorites: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_fired_slot: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    # 跨运行失败熔断（spec: 2026-08-19-schedule-circuit-breaker-retry-design.md）
    # None → 回退全局 settings.schedule_consecutive_fail_limit / schedule_retry_interval_minutes
    consecutive_fail_limit: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    retry_interval_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=True, default=0)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
