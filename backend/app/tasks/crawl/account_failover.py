"""搜索阶段账号级 failover（2026-11-10 新增）。

背景
----
下载阶段（阶段 1）早就有账号 failover：461 / 验证码 / -104 限权发生时
会登出失效账号 → 释放其 Chrome → 链式切到后续账号重试该篇笔记。

**搜索阶段此前完全没有 failover**。``throttled_search`` 抛出的
``AuthenticationRequired`` / ``VerificationRequired`` / ``XhsAccountRateLimited``
一路冒泡到 ``run_crawl`` 顶层 → 任务 PAUSED。

实际后果（2026-11-10 任务 #60 现场）：搜索接口命中风控（HTTP 461 / body
``code=0``）→ 任务直接 PAUSED → 用户必须手动去 Chrome 滑验证码 →
点「检测登录并继续」才能续跑。

设计
----
``AccountFailoverProxy`` 包住底层 adapter，**只拦截真正打搜索接口的两个调用**
（``search_recent`` / ``blogger_notes``）：命中账号级风控时切到下一个账号重试，
其余方法（``note`` / ``download`` / ``check_login`` / ``logout`` …）原样透传。

与下载阶段 failover 的两点有意差异
----------------------------------
1. **候选顺序是轮转**：失效账号之后的账号先试，最后才回到失效账号自己。
   搜索风控（461 / 滑块）几乎必然持续，优先换一个账号比原地重试有效。
   下载阶段保持原语义（primary = 失效账号本身），本次不改动。
2. **不登出失效账号**：搜索风控 ≠ 登录态失效，登出会清掉 cookie，
   反而让该账号需要重新扫码。下载阶段沿用「登出」语义，不改动。

3. **不改全局账号指针**：切换成功后通过 ``on_switched`` 回调把新账号/
   新 adapter 交回调用方（crawl_task），让**后续下载阶段**也用新账号继续，
   而不是搜索用 B、下载又退回 A。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from app.services.crawler import AuthenticationRequired, CrawlHalted, VerificationRequired
from app.services.xhs_api_client import XhsAccountRateLimited

logger = logging.getLogger(__name__)

# 账号级信号：登录态失效 / 需人工验证 / 账号被限权降权
ACCOUNT_LEVEL_ERRORS = (
    AuthenticationRequired,
    VerificationRequired,
    XhsAccountRateLimited,
)

# 控制流异常：不是账号失败，直接上抛
_CONTROL_FLOW_ERRORS = ("ExecutionStopped", "ExecutionSuperseded")

# 需要 failover 保护的调用（真正会打小红书搜索接口的）
_FAILOVER_METHODS = ("search_recent", "blogger_notes")


class AccountFailoverProxy:
    """搜索阶段账号 failover 代理。

    Args:
        inner: 底层 adapter（通常是 ``CompositeXhsAdapter``）。
        accounts: 账号列表（有序）。
        account_index: 当前账号下标。
        settings: 全局配置。
        db: 数据库会话（用于写任务日志）。
        task: 任务对象。
        platform: 目标平台（xhs / douyin），决定切账号时构造哪种 adapter。
        make_adapter: callable(account) -> adapter，按账号构造新 adapter。
        bind_task: 可选 callable(adapter)，新 adapter 构造后绑定任务上下文。
        on_switched: 可选 callable(new_adapter, new_index)，切换成功后回调，
            让调用方把全局 adapter / account_index 一并更新。
        chrome_pool: 可选 ChromePool，切账号前释放旧实例、切账号时申请新实例。
        open_login: callable(adapter, account) -> bool，打开该账号的登录页。
        wait_login: callable(adapter, account) -> bool，等待扫码完成。
        log_sink: 可选 callable(level, message)，写任务日志。
        on_account_blocked: 可选 callable(account)，账号被风控时回调（用于退避倍率上调）。
    """

    def __init__(
        self,
        *,
        inner: Any,
        accounts: list,
        account_index: int = 0,
        settings: Any = None,
        db: Any = None,
        task: Any = None,
        platform: str = "xhs",
        make_adapter: Callable[[Any], Any],
        bind_task: Callable[[Any], None] | None = None,
        on_switched: Callable[[Any, int], None] | None = None,
        chrome_pool: Any = None,
        open_login: Callable[[Any, Any], bool] | None = None,
        wait_login: Callable[[Any, Any], bool] | None = None,
        log_sink: Callable[[str, str], None] | None = None,
        on_account_blocked: Callable[[Any], None] | None = None,
    ) -> None:
        self._inner = inner
        self._accounts = list(accounts or [])
        self._index = account_index
        self._settings = settings
        self._db = db
        self._task = task
        self._platform = platform
        self._make_adapter = make_adapter
        self._bind_task = bind_task
        self._on_switched = on_switched
        self._chrome_pool = chrome_pool
        self._open_login = open_login
        self._wait_login = wait_login
        self._log_sink = log_sink
        self._on_account_blocked = on_account_blocked

    # ── 透传 ────────────────────────────────────────────────────────

    def __getattr__(self, name: str) -> Any:
        # 只在实例属性缺失时走这里（_inner 等以下划线开头的都是真属性）
        inner = self.__dict__.get("_inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)

    @property
    def inner(self) -> Any:
        return self._inner

    @property
    def account_index(self) -> int:
        return self._index

    # ── 被保护的调用 ────────────────────────────────────────────────

    def search_recent(self, query: str, recent_filter: str = "一周内") -> list[dict[str, Any]]:
        return self._guarded("search_recent", query, recent_filter)

    def blogger_notes(self, username: str, profile_url: str = "") -> list[dict[str, Any]]:
        return self._guarded("blogger_notes", username, profile_url)

    def _guarded(self, method_name: str, *args, **kwargs) -> Any:
        try:
            return getattr(self._inner, method_name)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 下面按类型分流
            if not self._is_account_level(exc):
                raise
            return self._failover(exc, method_name, *args, **kwargs)

    # ── failover 主流程 ─────────────────────────────────────────────

    def _is_account_level(self, exc: BaseException) -> bool:
        if type(exc).__name__ in _CONTROL_FLOW_ERRORS:
            return False
        return isinstance(exc, ACCOUNT_LEVEL_ERRORS)

    def _candidates(self) -> list:
        """候选账号顺序：失效账号之后轮转 → 失效账号自己（最后再试一次）。

        只有 1 个账号时返回空列表 —— 没有别的账号可切，重复调用同一个刚失效的
        账号没有意义（登录态失效需要人工扫码，重试只会把原始报错冲成
        CrawlHalted，丢掉「请扫码」这个关键信息）。
        """
        n = len(self._accounts)
        if n <= 1:
            return []
        idx = self._index
        return self._accounts[idx + 1:] + self._accounts[:idx] + [self._accounts[idx]]

    def _failover(self, exc: BaseException, method_name: str, *args, **kwargs) -> Any:
        accounts = self._accounts
        if not accounts:
            raise exc
        failed_account = accounts[self._index]
        self._log(
            "WARNING",
            f"搜索阶段账号级失败（{type(exc).__name__}: {str(exc)[:160]}），"
            f"账号 {getattr(failed_account, 'name', '?')} 触发 → 切换账号重试",
        )
        if self._on_account_blocked is not None:
            try:
                self._on_account_blocked(failed_account)
            except Exception:  # noqa: BLE001 - 退避记账失败不影响主流程
                pass
        last_exc: BaseException = exc
        candidates = self._candidates()
        if not candidates:
            # 没有可切换的其他账号 → 原样上抛，保留原始异常语义
            # （AuthenticationRequired 直接冒泡 → 任务 PAUSED 且报错里带「请扫码」）
            raise exc
        for candidate in candidates:
            if candidate is failed_account:
                # 失效账号自己放到最后：给一次瞬时抖动的机会
                self._log(
                    "INFO",
                    f"最后回退重试原账号 {getattr(candidate, 'name', '?')}",
                )
            try:
                new_adapter = self._prepare_adapter(candidate)
            except Exception as prep_exc:  # noqa: BLE001
                last_exc = prep_exc
                self._log("WARNING", f"账号 {getattr(candidate, 'name', '?')} 准备失败：{prep_exc}")
                continue
            try:
                result = getattr(new_adapter, method_name)(*args, **kwargs)
            except Exception as retry_exc:  # noqa: BLE001
                if not self._is_account_level(retry_exc):
                    # 非账号级错误（超时 / 参数错）→ 不继续换号，直接上抛
                    raise
                last_exc = retry_exc
                self._log(
                    "WARNING",
                    f"账号 {getattr(candidate, 'name', '?')} 仍失败（{type(retry_exc).__name__}: "
                    f"{str(retry_exc)[:120]}），尝试下一个账号",
                )
                continue
            # 成功 → 接管
            self._inner = new_adapter
            self._index = accounts.index(candidate)
            if self._on_switched is not None:
                self._on_switched(new_adapter, self._index)
            self._log(
                "INFO",
                f"账号切换成功：{getattr(failed_account, 'name', '?')} → "
                f"{getattr(candidate, 'name', '?')}（{method_name}）",
            )
            return result
        raise CrawlHalted(
            f"所有账号在搜索阶段均失效或被风控（{method_name}）。"
            f"最近一次错误：{type(last_exc).__name__}: {str(last_exc)[:200]}。"
            f"请在 Chrome 里完成验证码/重新登录后点击「检测登录并继续」。"
        )

    def _prepare_adapter(self, account) -> Any:
        """为候选账号准备一个可用 adapter（含 Chrome 申请 + 登录态确认）。"""
        if self._chrome_pool is not None:
            try:
                self._chrome_pool.acquire(account.session_name)
            except Exception as exc:  # noqa: BLE001 - 拿不到 Chrome 也继续试
                self._log("WARNING", f"账号 {getattr(account, 'name', '?')} Chrome 实例申请失败：{exc}")
        new_adapter = self._make_adapter(account)
        if self._bind_task is not None:
            self._bind_task(new_adapter)
        # 登录态确认：未登录 → 打开登录页等扫码；仍不行则抛，让调用方试下一个
        if self._open_login is not None or self._wait_login is not None:
            try:
                raw = new_adapter.check_login()
            except Exception:  # noqa: BLE001
                raw = None
            logged = bool(isinstance(raw, dict) and raw.get("logged_in"))
            if not logged:
                self._log(
                    "INFO",
                    f"账号 {getattr(account, 'name', '?')} 未登录，打开登录页等待扫码",
                )
                if self._open_login is not None:
                    try:
                        self._open_login(new_adapter, account)
                    except Exception as exc:  # noqa: BLE001
                        self._log("WARNING", f"打开登录页失败：{exc}")
                if self._wait_login is not None:
                    if not self._wait_login(new_adapter, account):
                        raise AuthenticationRequired(
                            f"账号 {getattr(account, 'name', '?')} 登录等待超时"
                        )
        return new_adapter

    def _log(self, level: str, message: str) -> None:
        if self._log_sink is not None:
            try:
                self._log_sink(level, message)
                return
            except Exception:  # noqa: BLE001 - 日志失败不影响主流程
                pass
        logger.log(
            {"WARNING": logging.WARNING, "INFO": logging.INFO}.get(level, logging.INFO),
            message,
        )
