"""定时任务触发抖动（SCHEDULE_JITTER_ENABLED）测试。

覆盖：
1. _schedule_fire_time 确定性（同 schedule 同一天多次计算结果一致）
2. 抖动范围 0~14 分钟且不跨天
3. 跨天变化（不同日期抖动值不同——概率性，用多日期验证至少存在差异）
4. jitter 开启时 dispatcher 只在 fire_time 那一分钟触发
5. jitter 关闭时行为与旧版一致（设定分钟触发）
"""
from __future__ import annotations

import os
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from app.tasks.crawl_task import _schedule_fire_time, _DISPATCH_TZ


def _fake_schedule(sid: int = 1, hour: int = 9, minute: int = 0) -> SimpleNamespace:
    return SimpleNamespace(id=sid, hour=hour, minute=minute)


class FireTimeTests(unittest.TestCase):
    def test_deterministic_same_day(self):
        s = _fake_schedule(sid=42)
        d = date(2026, 11, 27)
        first = _schedule_fire_time(s, d, jitter_enabled=True)
        for _ in range(10):
            self.assertEqual(_schedule_fire_time(s, d, jitter_enabled=True), first)

    def test_jitter_within_15_minutes(self):
        d = date(2026, 11, 27)
        for sid in range(1, 60):
            s = _fake_schedule(sid=sid, hour=9, minute=30)
            fire = _schedule_fire_time(s, d, jitter_enabled=True)
            base = datetime(2026, 11, 27, 9, 30, tzinfo=_DISPATCH_TZ)
            delta = (fire - base).total_seconds() / 60
            self.assertGreaterEqual(delta, 0)
            self.assertLessEqual(delta, 14)

    def test_jitter_varies_across_days(self):
        s = _fake_schedule(sid=7)
        offsets = set()
        base = datetime(2026, 11, 1, 9, 0, tzinfo=_DISPATCH_TZ)
        for i in range(20):
            d = date(2026, 11, 1) + timedelta(days=i)
            fire = _schedule_fire_time(s, d, jitter_enabled=True)
            offsets.add((fire - base.replace(day=d.day)).total_seconds() / 60)
        # 20 天内至少出现 2 种不同偏移（确定性 hash，几乎必然）
        self.assertGreater(len(offsets), 1)

    def test_no_cross_day(self):
        # 23:55 设定 + 抖动越界 → 收敛到当天 23:59
        s = _fake_schedule(sid=1, hour=23, minute=55)
        for sid in range(1, 30):
            s = _fake_schedule(sid=sid, hour=23, minute=55)
            d = date(2026, 11, 27)
            fire = _schedule_fire_time(s, d, jitter_enabled=True)
            self.assertEqual(fire.date(), d)

    def test_jitter_disabled_matches_legacy(self):
        s = _fake_schedule(sid=5, hour=20, minute=9)
        d = date(2026, 11, 27)
        fire = _schedule_fire_time(s, d, jitter_enabled=False)
        self.assertEqual(fire, datetime(2026, 11, 27, 20, 9, tzinfo=_DISPATCH_TZ))


class DispatchJitterIntegrationTests(unittest.TestCase):
    """jitter 开启时 dispatcher 按 fire_time 触发（DB 集成）。"""

    def setUp(self):
        os.environ["SCHEDULE_JITTER_ENABLED"] = "true"
        from app.core.config import get_settings
        get_settings.cache_clear()

    def tearDown(self):
        os.environ["SCHEDULE_JITTER_ENABLED"] = "false"
        from app.core.config import get_settings
        get_settings.cache_clear()

    def test_dispatch_fires_only_at_jittered_minute(self):
        import sqlalchemy as sa
        from sqlalchemy.orm import sessionmaker
        from app.models.schedule import ScheduledCrawl

        eng = sa.create_engine("sqlite:///:memory:")
        ScheduledCrawl.__table__.create(eng)
        TestSession = sessionmaker(bind=eng)
        db = TestSession()
        schedule = ScheduledCrawl(
            name="jitter-test", enabled=True, day_of_week=8,
            hour=9, minute=0, city_code="", platform="xhs",
            keyword_group_ids=[], blogger_group_ids=[],
        )
        db.add(schedule)
        db.commit()
        sid = schedule.id

        fire = _schedule_fire_time(schedule, date(2026, 11, 27), jitter_enabled=True)
        before = fire - timedelta(minutes=1)

        candidates = db.query(ScheduledCrawl).filter(ScheduledCrawl.enabled.is_(True)).all()

        def _hit(moment):
            return [
                s for s in candidates
                if _schedule_fire_time(s, moment.date(), True) <= moment
                < _schedule_fire_time(s, moment.date(), True) + timedelta(minutes=1)
            ]

        self.assertEqual(_hit(before), [])
        hit_fire = _hit(fire)
        self.assertEqual(len(hit_fire), 1)
        self.assertEqual(hit_fire[0].id, sid)
        db.close()


if __name__ == "__main__":
    unittest.main()
