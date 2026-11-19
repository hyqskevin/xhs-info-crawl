"""全局出站请求节拍器（2026-11-19 新增）。

背景
----
2026-11-17 20:09 任务 74 被小红书风控（success=0 / 160 篇一篇没抓到）。
现场日志证据::

    20:09:21 GET /api/sns/web/v1/user_posted?user_id=619ca5dc...
    20:09:21 GET /api/sns/web/v1/user_posted?user_id=658fe303...
    20:09:21 GET /api/sns/web/v1/user_posted?user_id=5c7a7281...
    20:09:22 GET /api/sns/web/v1/user_posted?user_id=6905c2c6...
    ... 5 秒内 18 个 user_posted，间隔 0~1 秒

根因是**限速覆盖不全**：项目已有三套节流器，但都挂在具体调用点上，
存在三个漏口：

1. **博主遍历路径无节流** —— ``crawl/search.py`` 的 ``for blogger in scope.bloggers``
   直接调 ``adapter.blogger_notes()``，而 ``throttled_search`` 的限速只作用于
   关键词搜索分支。博主路径是「一次一个 user_id」的连发，正是现场形态。
2. **限速器是 per-account 维度** —— 多账号时每个账号各有一份配额，
   实际总速率 = 账号数 × 单账号速率。
3. **双通道并发** —— ``CompositeAdapter`` 默认并行跑 API + DOM，
   同一次博主请求被放大成两次。

设计
----
本模块提供一个**进程级、全局**的出站节拍器：

- 所有对小红书的出站请求（API 通道 httpx / DOM 通道 opencli 子进程）
  在真正发出前都必须过一次 ``pacer.acquire()``。
- 节拍器内部用**单一时间线**排队，所以多账号、多通道、并发线程全部
  共享同一条速率线 —— 从物理上消除上面三个漏口。
- 间隔取 ``uniform(min, max)``，带随机抖动，避免固定节奏被识别为机器人。
- 命中风控时按账号维度放大间隔（复用 ``AdaptiveBackoff``）。

用法
----
::

    from app.services.global_request_pacer import get_pacer

    pacer = get_pacer(min_interval=2.5, max_interval=6.0)
    pacer.acquire(account="account-1")   # 返回实际等待秒数
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from app.services.rate_backoff import AdaptiveBackoff


@dataclass
class GlobalRequestPacer:
    """进程级全局出站节拍器。

    Args:
        min_interval: 两次出站请求之间的最小间隔（秒）。
        max_interval: 最大间隔（秒）。
        jitter: 在 [min, max] 之外再叠加的额外抖动上限（秒）。
        backoff: 账号级自适应退避器；命中风控的账号间隔被放大。
    """

    min_interval: float = 2.5
    max_interval: float = 6.0
    jitter: float = 1.0
    backoff: "AdaptiveBackoff | None" = None

    _last_request: float = field(default=0.0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def _next_interval(self, account: str | None) -> float:
        base = random.uniform(self.min_interval, self.max_interval)
        if self.backoff is not None and account:
            base *= self.backoff.multiplier(account)
        if self.jitter > 0:
            base += random.uniform(0, self.jitter)
        return base

    def acquire(self, account: str | None = None) -> float:
        """占用一个节拍槽位，返回实际等待秒数（0 = 立即可发）。

        本方法**会阻塞**：内部按 0.2s 分片 sleep，保证 stop 请求能及时中断。

        ⚠️ 2026-11-19 修复竞态：原实现是「peek → sleep → 记账」三步分离，
        并发线程会同时通过 peek 检查（都认为可以发）→ 实际请求量翻倍，
        正是双通道并行的场景。改为**先原子预约槽位再等待**：
        在锁内计算「本次可发时刻」并把它写回时间线，锁外再睡到那个时刻。
        这样 N 个并发请求严格排队，间隔恒定。
        """
        with self._lock:
            now = time.monotonic()
            last = self._last_request
            if last <= 0:
                ready_at = now
            else:
                ready_at = last + self._next_interval(account)
            # 原子预约：立刻把时间线推到本次预约时刻，
            # 后续线程会基于这个新时刻继续往后排。
            self._last_request = max(ready_at, now)
        delay = max(0.0, ready_at - now)
        if delay > 0:
            deadline = time.monotonic() + delay
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.2, remaining))
        return delay

    def peek(self, account: str | None = None) -> float:
        """非阻塞查询还需等待多少秒（不占用节拍槽位）。"""
        with self._lock:
            last = self._last_request
        if last <= 0:
            return 0.0
        need = last + self._next_interval(account) - time.monotonic()
        return max(0.0, need)

    def wait_interruptible(
        self,
        account: str | None = None,
        guard: Callable[[], None] | None = None,
    ) -> float:
        """可中断的节拍等待：每 0.2s 检查一次 guard（stop 请求立即中断）。

        与 ``acquire`` 一样采用「锁内原子预约 → 锁外等待」的顺序，
        保证并发线程严格排队（否则双通道并行会让请求量翻倍）。
        """
        with self._lock:
            now = time.monotonic()
            last = self._last_request
            if last <= 0:
                ready_at = now
            else:
                ready_at = last + self._next_interval(account)
            self._last_request = max(ready_at, now)
        delay = max(0.0, ready_at - now)
        deadline = time.monotonic() + delay
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if guard is not None:
                guard()
            time.sleep(min(0.2, remaining))
        # ⚠️ 2026-11-19 修复：原先这里无条件 `self._last_request = time.monotonic()`，
        # 会把**后续线程已预约的槽位覆盖掉** —— 场景：线程 A 预约 t=0 发，
        # 线程 B 预约 t=3 发（B 的 ready_at 已写入时间线），A 先醒来 → 把
        # 时间线拨回 t≈0 → B 也被允许在 t≈0 发 → 实际间隔塌缩。
        # 正确做法：只在「没有更晚的预约」时才推进时间线。
        with self._lock:
            if self._last_request <= ready_at:
                self._last_request = time.monotonic()
        return delay

    def reset(self) -> None:
        """重置节拍时间线（换账号 / 任务开始时用）。"""
        with self._lock:
            self._last_request = 0.0


# ── 进程级单例 ──────────────────────────────────────────────────────────
# 关键：必须是**全局一份**。多账号 / 双通道 / 多线程共用同一时间线，
# 这是本模块能堵住「per-account 限速器叠加放大速率」漏洞的前提。

_pacer: "GlobalRequestPacer | None" = None
_pacer_lock = threading.Lock()


def get_pacer(
    min_interval: float | None = None,
    max_interval: float | None = None,
    jitter: float | None = None,
    backoff: "AdaptiveBackoff | None" = None,
) -> GlobalRequestPacer:
    """取全局节拍器（首次调用时按给定参数构造，之后复用同一实例）。"""
    global _pacer
    with _pacer_lock:
        if _pacer is None:
            _pacer = GlobalRequestPacer(
                min_interval=2.5 if min_interval is None else min_interval,
                max_interval=6.0 if max_interval is None else max_interval,
                jitter=1.0 if jitter is None else jitter,
                backoff=backoff,
            )
        elif backoff is not None and _pacer.backoff is None:
            _pacer.backoff = backoff
        return _pacer


def configure_pacer(
    min_interval: float,
    max_interval: float,
    jitter: float = 1.0,
    backoff: "AdaptiveBackoff | None" = None,
) -> GlobalRequestPacer:
    """用给定参数重建全局节拍器（配置变更后调用；已有任务需重启）。"""
    global _pacer
    with _pacer_lock:
        _pacer = GlobalRequestPacer(
            min_interval=min_interval,
            max_interval=max_interval,
            jitter=jitter,
            backoff=backoff,
        )
        return _pacer


def reset_pacer() -> None:
    """清空节拍时间线（任务开始 / 账号切换后调用）。"""
    if _pacer is not None:
        _pacer.reset()
