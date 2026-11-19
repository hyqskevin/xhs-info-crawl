"""下载阶段频次控制（2026-11-09 新增）。

背景
----
原先项目只在**搜索阶段**做了频次控制（``search_interval_min/max`` + 周配额），
下载阶段（每篇笔记详情 + 每篇图片）**完全没有节流**。一次 mixed 任务 170 篇，
双通道并行时实际请求量是「篇数 × (1 + 图片数)」，两账号各承担一半 →
短时间内对小红书发起成百上千次请求 → 账号被降权，
API 返回 ``code=-104「您当前登录的账号没有权限访问」``，DOM 通道同时触发
``SECURITY_BLOCK``（风控拦截）。

现状（实测 2026-11-09）
----------------------
- 账号1：连续 5 次搜索（0.5s 间隔）全部正常
- 账号2：第 1 次即 ``-104``（非瞬时限流，是账号级降权）

设计
----
``NoteDownloadRateLimiter``：按「账号」维度的令牌间隔器。
- ``acquire(account)``：返回需要等待的秒数（0 = 立即可发）
- ``wait(account, guard)``：真正等待，用可中断 sleep（响应 stop 请求）

同时提供 ``account_cooldown`` 机制：单账号连续下载 N 篇后强制冷却，
避免单一账号成为风控焦点（配合多账号轮询）。
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from app.services.rate_backoff import AdaptiveBackoff


@dataclass
class NoteDownloadRateLimiter:
    """按账号维度的笔记下载节流器。

    Args:
        min_interval: 两次下载之间的最小间隔秒数。
        jitter: 随机抖动上限（秒），避免固定节奏被风控识别为机器人。
        cooldown_after: 连续下载多少篇后冷却（0 = 不冷却）。
        cooldown_seconds: 冷却时长（秒）。
        backoff: 可选的账号级自适应退避器；命中风控时该账号间隔被放大。
    """

    min_interval: float = 2.0
    jitter: float = 1.5
    cooldown_after: int = 0
    cooldown_seconds: float = 60.0
    backoff: "AdaptiveBackoff | None" = None

    _last_request: dict[str, float] = field(default_factory=dict)
    _since_cooldown: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _interval(self, account: str) -> float:
        """该账号的实际间隔 = 基准间隔 × 退避倍率 + 随机抖动。"""
        base = self.min_interval
        if self.backoff is not None:
            base = base * self.backoff.multiplier(account)
        return base + (random.uniform(0, self.jitter) if self.jitter > 0 else 0.0)

    def acquire(self, account: str) -> float:
        """返回还需等待的秒数（0 = 立即可发）。不阻塞。"""
        now = time.monotonic()
        with self._lock:
            # 冷却判定
            if (
                self.cooldown_after
                and self._since_cooldown.get(account, 0) >= self.cooldown_after
            ):
                last = self._last_request.get(account, 0.0)
                remain = self.cooldown_seconds - (now - last)
                if remain > 0:
                    return remain
                # 冷却结束 → 重置计数
                self._since_cooldown[account] = 0
            last = self._last_request.get(account)
            if last is None:
                return 0.0
            return max(0.0, (last + self._interval(account)) - now)

    def wait(
        self,
        account: str,
        guard: Callable[[], None] | None = None,
        *,
        count_toward_cooldown: bool = True,
    ) -> float:
        """等待到可以发下一个请求为止，返回实际等待秒数。

        count_toward_cooldown：是否计入「连续 N 篇后冷却」的计数。
        图片批次用 ``False`` —— 冷却阈值语义是「篇数」，图片不该贡献计数；
        但仍共享该账号的请求时间线（``_last_request``），
        保证「详情波」与「图片波」在同一账号上互相排队。
        """
        delay = self.acquire(account)
        if delay <= 0:
            self._mark_sent(account, count_toward_cooldown=count_toward_cooldown)
            return 0.0
        # 分片睡眠，每片检查 guard（stop 请求可及时中断）
        deadline = time.monotonic() + delay
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if guard is not None:
                guard()
            time.sleep(min(0.5, remaining))
        self._mark_sent(account, count_toward_cooldown=count_toward_cooldown)
        return delay

    def _mark_sent(self, account: str, *, count_toward_cooldown: bool = True) -> None:
        with self._lock:
            self._last_request[account] = time.monotonic()
            if count_toward_cooldown:
                self._since_cooldown[account] = self._since_cooldown.get(account, 0) + 1

    def note_cooldown_state(self, account: str) -> tuple[int, float]:
        """返回 (连续请求数, 冷却剩余秒数) —— 供日志观测。"""
        with self._lock:
            last = self._last_request.get(account, 0.0)
            since = self._since_cooldown.get(account, 0)
        remain = 0.0
        if self.cooldown_after and since >= self.cooldown_after:
            remain = max(0.0, self.cooldown_seconds - (time.monotonic() - last))
        return since, remain


def build_limiter(settings, backoff: AdaptiveBackoff | None = None) -> NoteDownloadRateLimiter:
    """按全局配置构造限流器。

    backoff: 账号级自适应退避器（可选）。传入后，被风控账号的下载间隔
    会被自动放大。
    """
    return NoteDownloadRateLimiter(
        min_interval=float(getattr(settings, "note_detail_interval_seconds", 2.0) or 0.0),
        jitter=float(getattr(settings, "note_detail_interval_jitter_seconds", 1.5) or 0.0),
        cooldown_after=int(getattr(settings, "account_cooldown_after_notes", 0) or 0),
        cooldown_seconds=float(getattr(settings, "account_cooldown_seconds", 60.0) or 0.0),
        backoff=backoff,
    )
