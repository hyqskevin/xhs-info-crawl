"""全局出站节拍器测试（2026-11-19）。

覆盖 11-17 任务 74 风控事故暴露的三个漏口：
1. 博主遍历路径（user_posted）无节流
2. per-account 限速器叠加 → 总速率翻倍
3. 双通道并发 → 每次请求发两次
"""
import time

import pytest

from app.services.global_request_pacer import (
    GlobalRequestPacer,
    configure_pacer,
    get_pacer,
    reset_pacer,
)
from app.services.rate_backoff import AdaptiveBackoff


def test_acquire_enforces_min_interval():
    """连续 acquire 之间必须间隔不小于 min_interval。"""
    pacer = GlobalRequestPacer(min_interval=0.3, max_interval=0.3, jitter=0.0)
    pacer.reset()
    t0 = time.monotonic()
    pacer.acquire("acct-1")
    pacer.acquire("acct-1")
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.3, f"第二次请求未等待（elapsed={elapsed:.3f}s）"


def test_single_timeline_across_accounts():
    """不同账号共享同一条速率线 —— 堵住「per-account 叠加导致总速率翻倍」。"""
    pacer = GlobalRequestPacer(min_interval=0.3, max_interval=0.3, jitter=0.0)
    pacer.reset()
    t0 = time.monotonic()
    pacer.acquire("acct-1")
    pacer.acquire("acct-2")  # 换账号不该绕过节流
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.3, f"换账号后未等待（elapsed={elapsed:.3f}s）"


def test_single_timeline_across_threads():
    """并发线程共享同一条速率线 —— 堵住「双通道并行把请求量翻倍」。"""
    import threading

    pacer = GlobalRequestPacer(min_interval=0.3, max_interval=0.3, jitter=0.0)
    pacer.reset()
    t0 = time.monotonic()
    threads = [threading.Thread(target=pacer.acquire, args=(f"acct-{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - t0
    # 4 个请求串行排队，至少 3 个间隔
    assert elapsed >= 0.9, f"并发请求未排队（elapsed={elapsed:.3f}s）"


def test_backoff_amplifies_interval_for_blocked_account():
    """命中风控的账号间隔被放大。"""
    backoff = AdaptiveBackoff(factor=2.0, max_factor=8.0)
    pacer = GlobalRequestPacer(min_interval=0.2, max_interval=0.2, jitter=0.0, backoff=backoff)
    pacer.reset()
    pacer.acquire("acct-1")
    backoff.record_block("acct-1")
    t0 = time.monotonic()
    pacer.acquire("acct-1")
    elapsed = time.monotonic() - t0
    # 基准 0.2 × 退避倍率 2.0 = 0.4
    assert elapsed >= 0.35, f"退避未生效（elapsed={elapsed:.3f}s）"


def test_wait_interruptible_calls_guard():
    """guard 被调用（stop 请求可中断等待）。"""
    pacer = GlobalRequestPacer(min_interval=0.5, max_interval=0.5, jitter=0.0)
    pacer.reset()
    pacer.acquire("acct-1")
    calls = []
    pacer.wait_interruptible("acct-1", guard=lambda: calls.append(1))
    assert calls, "guard 未被调用"


def test_get_pacer_is_singleton():
    """全局节拍器必须是单例 —— 多通道/多账号共用一条线的前提。"""
    a = get_pacer()
    b = get_pacer()
    assert a is b


def test_configure_pacer_replaces_instance():
    """configure_pacer 能重建节拍器（配置变更后生效）。"""
    p = configure_pacer(min_interval=1.5, max_interval=2.0, jitter=0.0)
    assert p.min_interval == 1.5
    assert get_pacer() is p


def test_reset_pacer_clears_timeline():
    """reset 后首个请求立即发出（不留上一任务的尾迹）。"""
    p = configure_pacer(min_interval=5.0, max_interval=5.0, jitter=0.0)
    p.acquire("acct-1")
    reset_pacer()
    t0 = time.monotonic()
    p.acquire("acct-1")
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"reset 未生效（elapsed={elapsed:.3f}s）"


def test_wait_interruptible_does_not_clobber_later_reservation():
    """wait_interruptible 醒来后不能把后续线程已预约的槽位覆盖回过去。

    防御性不变量（2026-11-19 加固）：``wait_interruptible`` 醒来后只在
    「没有更晚的预约」时才推进时间线，避免未来改动引入时间线回拨。
    实测中 ``acquire`` 的 ready_at 是局部变量、不依赖 _last_request 的后续值，
    所以当前实现未观察到实际塌缩 —— 但这里的断言锁住「时间线不回拨」这个
    不变量，防止回归。
    """
    import threading

    pacer = GlobalRequestPacer(min_interval=0.3, max_interval=0.3, jitter=0.0)
    pacer.reset()
    sent: list[float] = []
    barrier = threading.Barrier(2)

    def dom_call():
        barrier.wait()
        pacer.wait_interruptible("acct-dom")
        sent.append(time.monotonic())

    def api_call():
        barrier.wait()
        time.sleep(0.05)  # 确保 dom 先拿到第一个槽位
        pacer.acquire("acct-api")
        sent.append(time.monotonic())

    th_dom = threading.Thread(target=dom_call)
    th_api = threading.Thread(target=api_call)
    th_dom.start()
    th_api.start()
    th_dom.join()
    th_api.join()

    assert len(sent) == 2
    gap = abs(sent[0] - sent[1])
    assert gap >= 0.25, f"两个通道的请求间隔塌缩（gap={gap:.3f}s）"

    # 时间线不得回拨：等待结束后 _last_request 必须 >= 实际发出时刻
    assert pacer._last_request >= max(sent) - 0.01, (
        "节拍时间线被回拨，后续请求间隔会塌缩"
    )


def test_wait_interruptible_keeps_single_timeline_across_threads():
    """并发调用 wait_interruptible 也必须严格排队。"""
    import threading

    pacer = GlobalRequestPacer(min_interval=0.2, max_interval=0.2, jitter=0.0)
    pacer.reset()
    t0 = time.monotonic()
    threads = [
        threading.Thread(target=pacer.wait_interruptible, args=(f"acct-{i}",))
        for i in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.6, f"并发 wait_interruptible 未排队（elapsed={elapsed:.3f}s）"
