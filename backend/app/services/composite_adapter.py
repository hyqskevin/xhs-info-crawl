"""组合适配器：API 与 DOM 双通道**并行**抓取（鸭子类型兼容 OpenCLIAdapter）。

关联改造: 2026-11-05 xhs-info-crawl API-first 改造（任务 4）+ 2026-11-06 并行化（任务 11）

并行语义（2026-11-06）：
- API 通道（httpx 直连，不启子进程）与 DOM 通道（opencli 子进程）**同时发起**，
  先返回者立即给下游用，另一路在后台跑完后把**新增结果**合并进缓存，
  下次同方法调用（或搜索阶段收尾）时返回合并后的全集。
- 之所以敢并行：只有 DOM 通道碰 opencli 子进程，API 通道是纯 httpx，
  不存在两个 opencli 进程并发抢 npm symlink 的竞态
  （实测并发跑 opencli 会报 "Could not create symlink ... EEXIST"）。
- 合并键：note_id（platform_note_id）；同一条以先到者为准，缺失字段用后到者补。

异常语义（每路独立）：
- CredentialsMissing（无凭据/xhshow 缺失/CDP 导不出）→ 该路静默放弃
- AuthenticationRequired / VerificationRequired（登录态失效、风控）→ 该路放弃
- XhsApiError / 其他 OpenCLIError → 该路放弃 + WARNING
- ExecutionStopped / ExecutionSuperseded → 直通（控制流异常，绝不吞）

降级开关：
- settings.api_first_enabled = False → 只跑 DOM 通道（等于回到旧行为）。
- settings.parallel_channels_enabled = False → 只跑 API，DOM 不并发（等于回到串行版）。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from app.services.api_credentials import CredentialsMissing
from app.services.crawler import AuthenticationRequired, OpenCLIError, VerificationRequired
from app.services.note_identity import extract_platform_note_id
from app.services.xhs_api_adapter import XhsApiAdapter
from app.services.xhs_api_client import XhsAccountRateLimited, XhsApiError

logger = logging.getLogger(__name__)

# 直通异常：控制流，绝不回退、绝不吞
_CONTROL_FLOW = ("ExecutionStopped", "ExecutionSuperseded")


# 2026-11-09：账号级风控特征（opencli v2 错误码 + 消息关键词）。
# 关键认知：DOM 通道与 API 通道用的是**同一个账号**（同一 Chrome 实例、同一份 cookie），
# 因此账号被限权时切到 DOM 并不能绕过 —— 必须换账号或冷却。
# 所以这些错误要升级为「账号级」信号，触发 crawl_task 的 failover 换账号链。
_ACCOUNT_BLOCK_CODES = (
    "SECURITY_BLOCK",   # opencli: 风控拦截
    "EMPTY_RESULT",     # opencli: 页面无数据（token 过期 / 被风控）
    "security_block",
    "empty_result",
)

_ACCOUNT_BLOCK_KEYWORDS = (
    "安全验证", "请完成验证", "扫码验证", "异常访问验证",
    "risk control", "risk verification", "风控",
    "captcha", "被限权", "没有权限访问",
    # 「访问频繁 / 访问过于频繁 / 请求过于频繁」等表述都要覆盖
    "访问频繁", "访问过于频繁", "请求频繁", "请求过于频繁", "操作频繁",
)


def _is_account_level_block(exc: BaseException) -> bool:
    """判断异常是否属于「账号级风控」（需换账号 / 冷却，而非单篇重试）。"""
    text = f"{type(exc).__name__} {exc}".lower()
    if any(code.lower() in text for code in _ACCOUNT_BLOCK_CODES):
        return True
    return any(kw.lower() in text for kw in _ACCOUNT_BLOCK_KEYWORDS)


def _is_control_flow(exc: BaseException) -> bool:
    return type(exc).__name__ in _CONTROL_FLOW


def _port_from_cdp_endpoint(cdp_endpoint: str | None) -> int | None:
    """从 "http://127.0.0.1:9223" 提取端口号（失败返回 None）。"""
    if not cdp_endpoint:
        return None
    try:
        from urllib.parse import urlparse

        parsed = urlparse(cdp_endpoint if "://" in cdp_endpoint else f"http://{cdp_endpoint}")
        return int(parsed.port) if parsed.port else None
    except (ValueError, TypeError):
        return None


class CompositeXhsAdapter:
    """API + DOM 双通道并行适配器。"""

    def __init__(
        self,
        settings,
        api_adapter: XhsApiAdapter,
        opencli_adapter: Any,
    ) -> None:
        self.settings = settings
        self.api = api_adapter
        self.opencli = opencli_adapter
        # 鸭子类型容错：测试用 FakeAdapter 可能不带 session/cdp_endpoint/profile_alias
        self.session = getattr(opencli_adapter, "session", "xhs-crawler")
        self.cdp_endpoint = getattr(opencli_adapter, "cdp_endpoint", None)
        self.profile_alias = getattr(opencli_adapter, "profile_alias", None)
        self.last_channel: str = ""  # 最近一次成功调用的通道（验证/观测用）
        # 2026-11-09：账号被小红书限权（-104）标记 —— 上层据此跳过该账号
        self._rate_limited: bool = False
        # 2026-11-09：DOM 线程抛出的错误（merge_key → 异常）——
        # 用于判断「API 与 DOM 同时失败」时是否属于账号级风控（需换账号）
        self._dom_errors: dict[str, BaseException] = {}
        self._current_task_id: int | None = None
        self._current_run_token: str | None = None
        # ── 并行状态 ──
        # method_name → {cache_key: item}：合并后的结果缓存（按调用参数 key 归组）
        self._merged: dict[str, dict[str, dict[str, Any]]] = {}
        self._inflight: dict[str, threading.Thread] = {}
        # merge_key → DOM 通道是否已成功完成（空结果也算完成）
        self._dom_done: dict[str, bool] = {}
        # merge_key → DOM 通道抛出的账号级异常（登录失效/需验证），主路读到后上抛
        self._dom_fatal: dict[str, Exception] = {}
        # merge_key → DOM 通道的单值结果（note/download 这类非 list 返回）
        self._dom_single: dict[str, Any] = {}
        # DOM 通道可用性（None=未探测）。无 opencli 扩展时 DOM 通道必然超时，
        # 此时跳过后台线程，避免每个操作都白等 60s（2026-11-06 实测）。
        self._dom_available: bool | None = None
        self._lock = threading.Lock()

    # ── 生命周期 ─────────────────────────────────────────────────

    def bind_task(
        self,
        task_id: int,
        run_token: str | None = None,
        execution_guard: Callable[[], None] | None = None,
        warning_sink: Callable[[str], None] | None = None,
    ) -> None:
        self._current_task_id = task_id
        self._current_run_token = run_token
        self.api.bind_task(task_id, run_token, execution_guard, warning_sink)
        # 鸭子类型容错：测试 FakeAdapter 可能没有 bind_task
        bind = getattr(self.opencli, "bind_task", None)
        if bind is not None:
            bind(task_id, run_token, execution_guard, warning_sink)

    def _warn(self, message: str) -> None:
        """回退告警：优先走 opencli adapter 的 warning_sink（bind_task 注入，落任务日志）。"""
        sink = getattr(self.opencli, "_warning_sink", None)
        try:
            if sink is not None:
                sink(message)
            else:
                logger.warning(message)
        except Exception:  # noqa: BLE001
            logger.warning(message)

    def close_session(self) -> bool:
        """关闭前等并行线程收尾（避免后台线程还在写缓存）。"""
        self._join_inflight(timeout=180)
        ok_api = True
        try:
            ok_api = bool(self.api.close_session())
        except Exception:  # noqa: BLE001
            ok_api = True  # API close 失败不影响主流程
        ok_cli = bool(self.opencli.close_session())
        return ok_api and ok_cli

    def logout(self) -> bool:
        try:
            self.api.logout()
        except Exception:  # noqa: BLE001
            pass
        return bool(self.opencli.logout())

    # ── 内部调度 ─────────────────────────────────────────────────

    def _api_enabled(self) -> bool:
        return bool(getattr(self.settings, "api_first_enabled", False))

    def _parallel_enabled(self) -> bool:
        return bool(getattr(self.settings, "parallel_channels_enabled", True))

    def _call_single(self, method_name: str, channel: str, *args, **kwargs) -> Any:
        """单通道调用。channel ∈ {'api','dom'}。

        返回值语义：**None = 该路失败**（异常已降级为告警）；非 None = 成功，
        空列表 [] 也是成功（搜索无结果），不能与失败混淆。
        """
        target = self.api if channel == "api" else self.opencli
        try:
            result = getattr(target, method_name)(*args, **kwargs)
            # 对外统一用 "opencli" 标识 DOM 通道（与历史 last_channel 约定一致）
            self.last_channel = "api" if channel == "api" else "opencli"
            return result
        except CredentialsMissing as exc:
            # 仅「凭据不存在」是可降级项（该路放弃，另一路顶上）
            self._warn(f"[{channel}→放弃] {method_name}: 凭据不可用（{exc}）")
        except (AuthenticationRequired, VerificationRequired) as _exc:
            # ⚠️ 登录态失效 / 需人工验证 = 账号级信号。
            # API 路：cookie 过期是常态（账号 Chrome 实例重启后缓存即失效）→
            #   清凭据 + 重新导出 + 重试一次；仍失败则**返回 None**（该路放弃），
            #   由并行中的 DOM 路顶上（DOM 是人工扫码通道，能处理真正的掉线）。
            # DOM 路：直接上抛（DOM 失败即账号真的需要人工处理了）。
            if channel == "api" and isinstance(_exc, AuthenticationRequired):
                self._warn(f"[api→重试] {method_name}: 登录态失效，重新导出凭据后重试")
                if self._refresh_api_credentials():
                    try:
                        result = getattr(self.api, method_name)(*args, **kwargs)
                        self.last_channel = "api"
                        return result
                    except Exception as exc2:  # noqa: BLE001
                        self._warn(
                            f"[api→放弃] {method_name}: 重新导出后仍失败"
                            f"（{type(exc2).__name__}: {exc2}）"
                        )
                        return None
                self._warn(f"[api→放弃] {method_name}: 凭据重新导出失败，该路放弃")
                return None
            raise
        except XhsAccountRateLimited as exc:
            # 2026-11-09：账号被限权（-104）→ 重新导凭据无用，标记该账号需冷却。
            # 立即放弃该路（让 DOM 兜底），并置冷却标记供上层跳过该账号。
            self._rate_limited = True
            self._warn(f"[{channel}→放弃] {method_name}: 账号被限权，需冷却后重试（{exc}）")
        except XhsApiError as exc:
            self._warn(f"[{channel}→放弃] {method_name}: API 错误（{exc}）")
        except OpenCLIError as exc:
            self._warn(f"[{channel}→放弃] {method_name}: OpenCLI 错误（{exc}）")
        except Exception as exc:  # noqa: BLE001
            if _is_control_flow(exc):
                raise
            self._warn(f"[{channel}→放弃] {method_name}: 未知错误（{type(exc).__name__}: {exc}）")
        return None

    def _refresh_api_credentials(self) -> bool:
        """清掉失效凭据并重新从 CDP 导出（cookie 过期自愈）。

        返回 True 表示重新导出成功（调用方可重试）。
        """
        from app.services import api_credentials

        try:
            api_credentials.clear_credentials(self.settings, self.session)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.api._invalidate_client()  # noqa: SLF001 - 同包内协作
        except Exception:  # noqa: BLE001
            pass
        try:
            creds = api_credentials.ensure_credentials(
                self.settings, self.session, self.cdp_endpoint
            )
            return bool(creds.get("cookies"))
        except Exception as exc:  # noqa: BLE001
            self._warn(f"[api→重试] 凭据重新导出失败: {type(exc).__name__}: {exc}")
            return False

    def _merge_key(self, method_name: str, args: tuple, kwargs: dict) -> str:
        """同一次调用的归组 key（同一 method + 同参数 → 合并到同一份结果集）。"""
        parts = [method_name]
        for a in args:
            parts.append(str(a))
        for k in sorted(kwargs):
            parts.append(f"{k}={kwargs[k]}")
        return "|".join(parts)

    @staticmethod
    def _item_key(item: Any) -> str:
        """条目的去重键：优先 note_id，其次 url。"""
        if isinstance(item, dict):
            note_id = extract_platform_note_id(str(item.get("url") or ""))
            return note_id or str(item.get("url") or "").strip()
        return str(item)

    def _merge_into(self, merge_key: str, items: list[Any]) -> None:
        """把一批结果合并进缓存（同 key 后到者补缺失字段，不覆盖已有值）。"""
        with self._lock:
            bucket = self._merged.setdefault(merge_key, {})
            for item in items:
                if not isinstance(item, dict):
                    continue
                k = self._item_key(item)
                if not k:
                    continue
                exist = bucket.get(k)
                if exist is None:
                    bucket[k] = dict(item)
                else:
                    # 后到者只补空缺字段（先到者优先）
                    for field, value in item.items():
                        if not exist.get(field) and value:
                            exist[field] = value

    def _merged_items(self, merge_key: str) -> list[Any]:
        with self._lock:
            bucket = self._merged.get(merge_key, {})
            return list(bucket.values())

    def _join_inflight(self, timeout: float = 180) -> None:
        """等并行线程结束（超时则放弃等待）。

        2026-11-07 修复挂死风险：原来对每个线程串行 ``t.join(timeout=timeout)``，
        N 个残留线程就是 N × timeout 秒的串行等待（inflight 会随篇数累积）。
        改为**总预算**内并发 join：所有线程共享同一个 deadline，
        到点即放弃（daemon 线程，放弃不影响进程退出）。
        """
        with self._lock:
            threads = list(self._inflight.values())
            self._inflight.clear()
        if not threads:
            return
        deadline = time.monotonic() + timeout
        for t in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(timeout=remaining)

    def _dom_channel_usable(self) -> bool:
        """DOM 通道是否可用（opencli Browser Bridge 扩展是否已连接）。

        API 优先模式下 DOM 只是补漏通道；若账号 Chrome 实例没加载 opencli 扩展
        （.env 未配 OPENCLI_EXTENSION_PATH → headless 无扩展），DOM 命令必然超时。
        这时跳过后台线程，避免每个操作白等 60s。
        探测结果缓存（一个任务内只探一次）。
        """
        if self._dom_available is not None:
            return self._dom_available
        cdp = self.cdp_endpoint
        if not cdp:
            # 无 CDP 端点 ≠ DOM 通道不可用（DOM 命令走 opencli daemon，
            # 未必绑定账号实例）→ 保持乐观，尝试一次（2026-11-06 修复：
            #   原先直接判 False → API 失败时没有 DOM 兜底 → 整批任务失败）
            self._dom_available = True
            return True
        # 允许测试注入（避免依赖真实 CDP 实例）
        probe = getattr(self, "_dom_availability_probe", None)
        if callable(probe):
            try:
                self._dom_available = bool(probe(cdp))
            except Exception:  # noqa: BLE001
                self._dom_available = False
            return self._dom_available
        try:
            from app.services.opencli_extension import cdp_has_extension

            # ⚠️ cdp_has_extension 收的是**端口号**，不是 endpoint 字符串
            # （2026-11-06 修复：之前传了 "http://127.0.0.1:9223" → 探测恒失败
            #   → DOM 通道被恒判不可用 → API 失败时没有兜底）
            port = _port_from_cdp_endpoint(cdp)
            if port is None:
                self._dom_available = False
            else:
                self._dom_available = bool(cdp_has_extension(port))
        except Exception:  # noqa: BLE001
            self._dom_available = False
        if not self._dom_available:
            # 探测不可达（CDP 没起）≠ DOM 命令一定不可用 → 保持乐观，尝试一次。
            # DOM 命令自身失败会快速抛错（比 60s 超时好），
            # 彻底放弃只发生在「端点可达但确实没装扩展」时。
            self._dom_available = True
        if not self._dom_available:
            logger.info(
                "[组合适配器] 账号 Chrome 未加载 opencli 扩展 → 跳过 DOM 补漏通道"
                "（仅用 API 通道；需要 DOM 通道请配置 OPENCLI_EXTENSION_PATH）"
            )
        return self._dom_available

    def _spawn_dom(self, method_name: str, merge_key: str, *args, **kwargs) -> None:
        """后台跑 DOM 通道，结果合并进缓存。"""

        def _runner() -> None:
            try:
                items = self._call_single(method_name, "dom", *args, **kwargs)
                if items is not None:
                    # 空列表也是有效结果（该路成功但无命中）→ 记录状态供主路判断
                    self._dom_done[merge_key] = True
                    # 判定是否为「条目列表」：全是 dict 才算（search/blogger_notes）；
                    # Path 列表（download）与 dict/None（note）都按单值结果整体存。
                    is_item_list = (
                        isinstance(items, list)
                        and items
                        and all(isinstance(i, dict) for i in items)
                    )
                    if is_item_list:
                        self._merge_into(merge_key, items)
                    else:
                        self._dom_single[merge_key] = items
            except (AuthenticationRequired, VerificationRequired) as exc:
                # 账号级信号：记录下来。仅当 API 路也失败（DOM 成为唯一路径）时上抛，
                # 否则 API 已成功即证明登录有效，DOM 自身的失败不影响结果。
                self._dom_fatal[merge_key] = exc
            except Exception as exc:  # noqa: BLE001
                if _is_control_flow(exc):
                    logger.info("并行 DOM 通道控制流异常（忽略）: %s", type(exc).__name__)
                else:
                    # 2026-11-09：记录 DOM 错误，供主路判断是否属账号级风控
                    with self._lock:
                        self._dom_errors[merge_key] = exc

        with self._lock:
            if merge_key in self._inflight:
                return  # 同 key 已在跑
            t = threading.Thread(target=_runner, name=f"dom-{method_name}", daemon=True)
            self._inflight[merge_key] = t
        t.start()

    def _call(self, method_name: str, *args, **kwargs) -> Any:
        """双通道并行调度：API 立即返回结果，DOM 并行跑并合并补漏。"""
        if not self._api_enabled():
            result = self._call_single(method_name, "dom", *args, **kwargs)
            if result is None:
                # 2026-11-29：纯 DOM 模式下 _call_single 把异常降级为 None，
                # 若直接返回 None，search.py 在 try 块外 len(None) → TypeError
                # 中止整个任务（一个博主失败拖累全部）。抛 OpenCLIError 让上层
                # 按「该博主失败」continue，与 api_first=True 时 DOM 失败语义一致。
                raise OpenCLIError(f"{method_name}: DOM 通道调用失败（详见上方告警）")
            return result, "opencli"

        merge_key = self._merge_key(method_name, args, kwargs)
        self._rate_limited = False  # 每次调用重置（-104 是按调用观测的账号级信号）
        # 并行模式：DOM 通道后台跑，API 通道前台跑（谁快用谁）
        if self._parallel_enabled():
            # DOM 通道不可用（无扩展）→ 只跑 API，不起后台线程（否则每操作白等超时）
            if self._dom_channel_usable():
                self._spawn_dom(method_name, merge_key, *args, **kwargs)
            api_result = self._call_single(method_name, "api", *args, **kwargs)
            if api_result is None:
                # API 失败 → 等 DOM（已在跑）并用其结果。
                # DOM 成功但结果为空（[]）也是有效结果 → 返回空列表，不算失败。
                if not self._dom_channel_usable():
                    raise OpenCLIError(
                        f"{method_name}: API 通道失败，且 DOM 通道不可用"
                        "（账号 Chrome 未加载 opencli 扩展）"
                    )
                self._join_inflight(timeout=180)
                # DOM 抛了账号级异常（登录失效/需验证）→ 上抛，任务 PAUSED
                fatal = self._dom_fatal.get(merge_key)
                if fatal is not None:
                    raise fatal
                if self._dom_done.get(merge_key):
                    # 单值方法（note/download）：直接取 DOM 的结果
                    if merge_key in self._dom_single:
                        self.last_channel = "opencli"
                        return self._dom_single[merge_key], "opencli"
                    # 列表方法：取合并结果
                    merged = self._merged_items(merge_key)
                    self.last_channel = "opencli"
                    return merged, "opencli"
                # 2026-11-09：API 路报 -104（账号被限权）→ 抛专用异常，
                # 让上层 crawl_task 走 failover 链换账号，而不是整任务 PAUSED。
                if self._rate_limited:
                    raise XhsAccountRateLimited(
                        f"{method_name}: 账号被小红书限权（code=-104），"
                        "API 与 DOM 通道均无法完成，需切换账号或冷却后重试"
                    )
                # 2026-11-09：DOM 路报账号级风控（SECURITY_BLOCK / EMPTY_RESULT 等）
                # → 同样按「账号被限权」处理，走 failover 换账号。
                # 关键认知：DOM 与 API 用的是**同一个账号**（同一 Chrome / 同一 cookie），
                # 所以「切到 DOM」并不能绕过限权 —— 只能换账号。
                dom_err = self._dom_errors.get(merge_key)
                if dom_err is not None and _is_account_level_block(dom_err):
                    raise XhsAccountRateLimited(
                        f"{method_name}: DOM 通道报账号级风控（{type(dom_err).__name__}: "
                        f"{str(dom_err)[:120]}），需切换账号或冷却后重试"
                    ) from dom_err
                raise OpenCLIError(f"{method_name}: API 与 DOM 通道均失败")
            # API 成功 → 直接返回。
            # 注意：DOM 是「补漏通道」，它自己的认证失败（如该路走默认 profile
            # 而未登录）不应影响 API 已成功的结果 —— API 成功即证明登录态有效。
            # 返回 API 结果（主）+ DOM 补充的额外条目（补漏）。
            # 顺序：API 条目在前（主通道优先），DOM 独有的追加在后。
            merged = self._merged_items(merge_key)
            extra = self._diff_items(merged, api_result)
            if extra:
                result_list = list(api_result) + extra
                self._merge_into(merge_key, result_list)
                return result_list, "api"
            return api_result, "api"

        # 串行模式（兼容旧行为）：API 失败才回退 DOM
        api_result = self._call_single(method_name, "api", *args, **kwargs)
        if api_result is not None:
            return api_result, "api"
        # API 失败 → DOM 成为唯一路径：其账号级异常必须上抛（任务 PAUSED）
        dom_result = self._call_single(method_name, "dom", *args, **kwargs)
        if dom_result is None:
            raise OpenCLIError(f"{method_name}: API 与 DOM 通道均失败")
        return dom_result, "opencli"

    @staticmethod
    def _diff_items(merged: list[Any], primary: list[Any]) -> list[Any]:
        """merged 中不在 primary 里的条目（DOM 补漏到的额外结果）。"""
        primary_keys = {CompositeXhsAdapter._item_key(i) for i in primary if isinstance(i, dict)}
        return [m for m in merged if CompositeXhsAdapter._item_key(m) not in primary_keys]

    # ── 登录态 ───────────────────────────────────────────────────

    def check_login(self, foreground: bool = False, timeout: int | None = None) -> dict[str, Any]:
        """聚合登录预检：API ping 成功即 logged_in；否则透传 DOM 结果。

        对 DOM 通道用鸭子类型容错调用（测试 FakeAdapter 可能只有 check_login()）。
        """
        if self._api_enabled():
            try:
                api_raw = self.api.check_login(foreground=foreground, timeout=timeout)
                if isinstance(api_raw, dict) and api_raw.get("logged_in"):
                    self.last_channel = "api"
                    return {**api_raw, "channel": "api"}
            except (CredentialsMissing, AuthenticationRequired, XhsApiError):
                pass  # API 侧不可用 → 看 DOM
        import inspect

        try:
            sig = inspect.signature(self.opencli.check_login)
            kwargs: dict[str, Any] = {}
            if "foreground" in sig.parameters:
                kwargs["foreground"] = foreground
            if "timeout" in sig.parameters:
                kwargs["timeout"] = timeout
            raw = self.opencli.check_login(**kwargs)
        except (TypeError, ValueError):
            raw = self.opencli.check_login()
        self.last_channel = "opencli"
        if isinstance(raw, dict):
            return {**raw, "channel": "opencli"}
        return raw

    def fetch_my_user_id(self) -> str | None:
        try:
            uid = self.api.fetch_my_user_id()
            if uid:
                self.last_channel = "api"
                return uid
        except Exception:  # noqa: BLE001
            pass
        uid = self.opencli.fetch_my_user_id()
        self.last_channel = "opencli"
        return uid

    # ── 采集（双通道） ───────────────────────────────────────────

    def search_recent(self, query: str, recent_filter: str = "一周内") -> list[dict[str, Any]]:
        result, _ = self._call("search_recent", query, recent_filter)
        return result

    def note(self, url: str) -> dict[str, Any]:
        result, _ = self._call("note", url)
        return result

    def blogger_notes(self, username: str, profile_url: str = "") -> list[dict[str, Any]]:
        result, _ = self._call("blogger_notes", username, profile_url)
        return result

    def download(self, url: str, output_dir: Path, *, settle_timeout: float = 30.0) -> list[Path]:
        # 只传位置参数：OpenCLIAdapter.download 签名为 (url, output_dir)，
        # 多传 settle_timeout 会 TypeError（2026-11-05 回归发现）
        result, _ = self._call("download", url, output_dir)
        return result

    # ── DOM 专属（登录页/扫码类，API 无此概念） ───────────────────

    def run(self, args: list[str], **kwargs) -> Any:
        """透传 opencli 子命令（open_account_login / 诊断脚本依赖）。仅走 DOM。"""
        return self.opencli.run(args, **kwargs)

    def _browser_args(self, *parts: str) -> list[str]:
        """browser 子命令参数（版本自适应）→ 透传给 DOM 适配器。

        opencli v2 的 browser 子命令用 --session 选项（位置参数形式已失效，
        2026-11-06 实测报 "unknown command 'xhs-account-1'"）。
        组合适配器也要提供这个方法，否则调用方拿不到版本自适应能力。
        """
        builder = getattr(self.opencli, "_browser_args", None)
        if callable(builder):
            return builder(*parts)
        return ["browser", self.session, *parts]

    def open_login(self, *args, **kwargs) -> Any:
        return self.opencli.open_login(*args, **kwargs)


def make_composite_adapter(
    settings,
    session: str,
    cdp_endpoint: str | None,
    profile_alias: str | None,
    opencli_adapter_cls=None,
) -> CompositeXhsAdapter:
    """按账号构造组合适配器（crawl_task 的 adapter 工厂统一入口）。

    opencli_adapter_cls：OpenCLI 通道的适配器类，默认 app.services.opencli_adapter.OpenCLIAdapter。
    支持从调用方模块命名空间传入（crawl_task 传入自身模块的 OpenCLIAdapter 属性），
    保持既有测试 monkeypatch.setattr(crawl_task, "OpenCLIAdapter", ...) 的兼容。
    """
    if opencli_adapter_cls is None:
        from app.services.opencli_adapter import OpenCLIAdapter as opencli_adapter_cls  # noqa: N813

    api = XhsApiAdapter(settings, session=session, cdp_endpoint=cdp_endpoint, profile_alias=profile_alias)
    cli = opencli_adapter_cls(settings, session=session, cdp_endpoint=cdp_endpoint, profile_alias=profile_alias)
    return CompositeXhsAdapter(settings, api_adapter=api, opencli_adapter=cli)
