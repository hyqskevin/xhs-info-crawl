"""账号级自适应退避（2026-11-10 新增）。

背景
----
原先小红书链路的频率控制全是**固定区间随机**：

- 搜索间隔 ``uniform(search_interval_min, search_interval_max)``
- 详情下载间隔 ``min_interval + uniform(0, jitter)``

即「不管有没有被风控，节奏都一样」。这有两个问题：

1. **不看信号**：账号刚被风控（461 / -104 / SECURITY_BLOCK），
   下一次请求还是照常间隔发出去 → 继续撞风控；
2. **不看历史**：一个账号连续被限流 N 次，间隔还是原样。

设计
----
``AdaptiveBackoff``：按**账号**维度维护一个退避倍率。

- ``record_block(account)``：收到风控/限流信号 → 该账号倍率 ``× factor``
  （有上限 ``max_factor``），并累加 ``consecutive_blocks``。
- ``record_success(account)``：连续成功 ``recover_after`` 次 → 倍率
  逐步回落（``÷ factor``，最低回到 1.0）；成功一次就清零
  ``consecutive_blocks``。
- ``multiplier(account)``：当前倍率（默认 1.0）。

倍率作用于**实际等待时长**：最终间隔 = ``base_interval × multiplier + jitter``。

「换账号后重置」：``reset(account)`` 把该账号倍率清回 1.0，
由上层在账号切换成功时调用。

为什么独立成模块
----------------
搜索间隔（``search_rate_limit.SearchRateLimiter``）与详情下载间隔
（``download_rate_limit.NoteDownloadRateLimiter``）是两套独立的限流器，
但**风控信号是同一个账号级的**——被风控的账号搜索和下载都要退避。
所以退避状态独立成共享对象，由 crawl_task 构造一次、注入两套限流器。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass
class AdaptiveBackoff:
    """账号级自适应退避倍率表。

    Args:
        factor: 每次收到风控信号时倍率乘以的系数（>1）。
        max_factor: 倍率上限。
        recover_after: 连续成功多少次后开始回落倍率。
    """

    factor: float = 1.5
    max_factor: float = 8.0
    recover_after: int = 3

    _multipliers: dict[str, float] = field(default_factory=dict)
    _consecutive_blocks: dict[str, int] = field(default_factory=dict)
    _consecutive_successes: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def multiplier(self, account: str) -> float:
        """该账号当前的退避倍率（默认 1.0）。"""
        with self._lock:
            return self._multipliers.get(account, 1.0)

    def record_block(self, account: str) -> float:
        """记录一次风控/限流信号 → 倍率上调，返回新倍率。"""
        with self._lock:
            current = self._multipliers.get(account, 1.0)
            new_mult = min(current * self.factor, self.max_factor)
            self._multipliers[account] = new_mult
            self._consecutive_blocks[account] = self._consecutive_blocks.get(account, 0) + 1
            self._consecutive_successes[account] = 0
            return new_mult

    def record_success(self, account: str) -> float:
        """记录一次成功 → 连续成功计数 +1，达阈值则倍率回落，返回当前倍率。"""
        with self._lock:
            self._consecutive_blocks[account] = 0
            succ = self._consecutive_successes.get(account, 0) + 1
            self._consecutive_successes[account] = succ
            current = self._multipliers.get(account, 1.0)
            if succ >= max(1, self.recover_after) and current > 1.0:
                new_mult = max(1.0, current / self.factor)
                self._multipliers[account] = new_mult
                self._consecutive_successes[account] = 0
                return new_mult
            return current

    def reset(self, account: str) -> None:
        """换账号后重置该账号的退避状态。"""
        with self._lock:
            self._multipliers.pop(account, None)
            self._consecutive_blocks.pop(account, None)
            self._consecutive_successes.pop(account, None)

    def reset_all(self) -> None:
        """清空全部账号的退避状态（任务重启时用）。"""
        with self._lock:
            self._multipliers.clear()
            self._consecutive_blocks.clear()
            self._consecutive_successes.clear()

    def snapshot(self) -> dict[str, float]:
        """观测用：各账号当前倍率。"""
        with self._lock:
            return dict(self._multipliers)


def build_backoff(settings) -> AdaptiveBackoff:
    """按全局配置构造退避器。"""
    return AdaptiveBackoff(
        factor=float(getattr(settings, "rate_limit_backoff_factor", 1.5) or 1.0),
        max_factor=float(getattr(settings, "rate_limit_backoff_max_factor", 8.0) or 1.0),
        recover_after=int(getattr(settings, "rate_limit_backoff_recover_after", 3) or 1),
    )
