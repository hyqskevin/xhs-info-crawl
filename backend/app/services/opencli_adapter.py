import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
from app.core.config import Settings
from app.services.crawler import (
    AuthenticationRequired,
    OpenCLITimeout,
    OpenCLIError,
    VerificationRequired,
    BrowserProfileNotConnected,
    is_verification_required,
)
from app.services.global_request_pacer import get_pacer

logger = logging.getLogger(__name__)


class OpenCLIAdapter:
    def __init__(
        self,
        settings: Settings,
        session: str = "xhs-crawler",
        cdp_endpoint: str | None = None,
        profile_alias: str | None = None,
    ) -> None:
        """opencli 子进程适配器。

        Args:
            settings: 全局配置
            session: opencli browser session 名（逻辑命名空间；也是 opencli profile alias）
            cdp_endpoint: 可选 CDP 端点 URL（如 http://127.0.0.1:9223）。传了后
                所有子进程通过环境变量 OPENCLI_CDP_ENDPOINT=<endpoint> 路由到对应
                Chrome 实例，实现账号级 cookie 隔离。
                None = 用当前 Chrome Browser Bridge 默认 profile（向后兼容）。
            profile_alias: opencli --profile <alias> 路由通道（2026-08-24 加入）。
                设置后所有 run() 调用会在 cmd 前缀插入 ['--profile', <alias>]，
                路由到该 Chrome profile 的 Browser Bridge 扩展实例。
                实测 profile_alias 与 cdp_endpoint 互斥：profile_alias 已能完美隔离，
                不依赖独立 Chrome 实例（spec 2026-08-24 §3.1）。
                默认从 settings.opencli_default_profile 读取，可被 XhsAccount.session_name 覆盖。
        """
        self.settings = settings
        self.session = session
        self.cdp_endpoint = cdp_endpoint
        # 优先用显式传入的 profile_alias；否则用 settings.opencli_default_profile；
        # 都没有 → None（向后兼容：不注入 --profile）
        self.profile_alias = (
            profile_alias
            if profile_alias is not None
            else getattr(settings, "opencli_default_profile", None)
        )
        self._bin = (settings.opencli_bin or "opencli").strip() or "opencli"
        # opencli 版本自适应（2026-11-05 升级 v2.0.2）：
        #   v1.x: `opencli browser <session> <cmd>`（session 是位置参数）
        #   v2.x: `opencli browser --session <name> <cmd>`（session 是选项参数）
        #   v2.x: 成功输出统一为 {"ok":true,"data":...} 信封；v1.x 输出裸值
        # 用 --version 探测一次并缓存，避免每条命令都多付一次进程启动成本。
        self._cli_major: int | None = None
        self._current_task_id: int | None = None
        self._current_run_token: str | None = None
        self._execution_guard: Callable[[], None] | None = None
        self._warning_sink: Callable[[str], None] | None = None
        self._preserve_browser_tab = False

    def bind_task(
        self,
        task_id: int,
        run_token: str | None = None,
        execution_guard: Callable[[], None] | None = None,
        warning_sink: Callable[[str], None] | None = None,
    ) -> None:
        """绑定当前抓取任务 ID；所有后续 run() 调用都会注册到 task_registry。

        用法：
            adapter.bind_task(task.id)
            ... # 所有 run() 调用都会带 task_id
        """
        self._current_task_id = task_id
        self._current_run_token = run_token
        self._execution_guard = execution_guard
        self._warning_sink = warning_sink

    def _assert_execution_active(self, enforce_execution: bool) -> None:
        if enforce_execution and self._execution_guard is not None:
            self._execution_guard()

    def _warn(self, message: str) -> None:
        try:
            if self._warning_sink is not None:
                self._warning_sink(message)
            else:
                logger.warning(message)
        except Exception:
            logger.exception("OpenCLI warning sink failed")

    def _close_browser_tab(self) -> None:
        if self._preserve_browser_tab:
            return
        try:
            self.run(
                self._browser_args("close"),
                enforce_execution=False,
                timeout=10,
            )
        except Exception as exc:
            self._warn(f"浏览器标签页清理失败: {exc}")

    def _sweep_tabs(self) -> int | None:
        """关闭本会话 Chrome 实例里的所有残留标签页，保留 1 个常驻页。

        保留策略：第一个 xiaohongshu.com 页 → 无则 active 页 → 再无则第 0 个。
        保留页让下个任务的 check_login eval 直接命中（快路径），也避免
        Chrome 零页面 → No current window 循环（2026-09-04 事故）。

        Returns:
            成功关闭的标签页数量；tab list 失败或返回异常时 None（调用方回退关当前页）。
        """
        try:
            tabs = self.run(
                self._browser_args("tab", "list"),
                enforce_execution=False,
                timeout=10,
            )
        except Exception as exc:
            self._warn(f"标签页清理失败（tab list 不可用，回退关闭当前页）: {exc}")
            return None
        if not isinstance(tabs, list) or not tabs:
            return None

        def _is_xhs(t: dict) -> bool:
            return "xiaohongshu.com" in str(t.get("url") or "")

        keep = next((t for t in tabs if _is_xhs(t)), None)
        if keep is None:
            keep = next((t for t in tabs if t.get("active")), tabs[0])
        keep_page = keep.get("page")

        closed = 0
        for t in tabs:
            page = t.get("page")
            if page is None or page == keep_page:
                continue
            try:
                self.run(
                    self._browser_args("tab", "close", str(page)),
                    enforce_execution=False,
                    timeout=10,
                )
                closed += 1
            except Exception as exc:
                self._warn(f"关闭标签页 {page} 失败（继续清理其余）: {exc}")
        return closed

    def close_session(self) -> int | None:
        """任务结束清理：sweep 掉所有残留标签页（保留 1 个常驻页）。

        安全验证保留页（_preserve_browser_tab=True）跳过 sweep 走原关闭路径。
        tab list 不可用时回退关闭当前页。返回关闭数量（回退时 None）。
        """
        preserve = self._preserve_browser_tab
        self._preserve_browser_tab = False
        if not preserve:
            closed = self._sweep_tabs()
            if closed is not None:
                return closed
        self._close_browser_tab()
        return None

    def logout(self) -> bool:
        """登出当前账号：经 opencli browser <session> eval 清 localStorage + 全部 cookie。

        Args:
            None

        Returns:
            True 登出成功；opencli/CDP 不可用时报错被捕获，返回 False 且不抛（切换流程可安全继续）。

        经 ``run(..., enforce_execution=False)`` 执行，避免任务停止 guard 中断登出。
        """
        script = (
            "(function(){try{"
            "localStorage.clear();"
            "document.cookie.split(';').forEach(function(c){"
            "var n=c.split('=')[0].trim();"
            "document.cookie=n+'=;expires=Thu, 01 Jan 1970 00:00:00 GMT;path=/';"
            "});return true;}catch(e){return false;}})()"
        )
        try:
            raw = self.run(
                self._browser_args("eval", script),
                enforce_execution=False,
                timeout=10,
            )
            return raw is not False and raw is not None
        except (OpenCLITimeout, OpenCLIError, AuthenticationRequired, VerificationRequired):
            logger.info("logout 失败（session=%s），忽略", self.session)
            return False
        except Exception:  # noqa: BLE001 - 登出失败不阻断切换流程
            logger.warning("logout 异常（session=%s），忽略", self.session)
            return False

    @staticmethod
    def _kill_and_reap(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()

    def _command_timeout(self) -> int:
        # Python 层超时 = opencli 内部超时 + 30 秒缓冲，缩短超时让 worker 能及时响应停止信号
        try:
            inner = int(os.environ.get('OPENCLI_BROWSER_COMMAND_TIMEOUT', '30'))
        except (TypeError, ValueError):
            inner = 30
        return max(inner + 30, 60)

    def _cli_major_version(self) -> int:
        """探测 opencli CLI 主版本号（1 或 2），结果缓存。

        v2.0.2 改变了 browser 子命令的 session 传参方式（位置参数 → 选项参数），
        且成功输出加了 {ok,data} 信封。这里做一次 --version 探测后缓存，
        避免每条命令都多付一次进程启动开销。
        """
        if self._cli_major is not None:
            return self._cli_major
        major = 1
        try:
            proc = subprocess.run(
                [self._bin, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            raw = (proc.stdout or proc.stderr or "").strip()
            match = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
            if match:
                major = int(match.group(1))
        except Exception:
            logger.warning("opencli --version 探测失败，按 v1 语法兜底")
            major = 1
        self._cli_major = major
        logger.info("opencli CLI 主版本探测结果：v%d", major)
        return major

    def _browser_args(self, *parts: str) -> list[str]:
        """构造 browser 子命令参数，兼容 v1（位置 session）与 v2（--session 选项）。"""
        if self._cli_major_version() >= 2:
            return ["browser", "--session", self.session, *parts]
        return ["browser", self.session, *parts]

    def run(
        self,
        args:list[str],
        *,
        task_id: int | None = None,
        run_token: str | None = None,
        enforce_execution: bool = True,
        timeout: int | None = None,
    ) -> Any:
        """执行 opencli 子进程命令。

        Args:
            args: opencli 子命令及参数
            task_id: 当前抓取任务 ID；如果传了，会把子进程 PID 注册到 task_registry，
                让用户点"停止抓取"时能立即 SIGTERM 当前 note。
                如果没传，使用 adapter._current_task_id（由 bind_task 设置）。
        """
        effective_task_id = task_id if task_id is not None else self._current_task_id
        effective_run_token = run_token if run_token is not None else self._current_run_token
        self._assert_execution_active(enforce_execution)
        # 2026-11-19：全局出站节拍器 —— DOM 通道与 API 通道共享同一条速率线。
        # 起因：11-17 任务 74 被风控（博主遍历 5 秒连发 18 个请求）。
        # 不加这一层时，CompositeAdapter 的双通道并行会把每次请求翻倍。
        #
        # ⚠️ 此处**刻意不传 guard**：执行栅栏（_assert_execution_active）的调用点
        # 是「进程 spawn 前」与「注册后」两处，构成一个固定契约
        # （见 test_opencli_execution_fence.py 的 checks == 2 断言）。
        # 节拍等待里再插一次会破坏该契约。
        # stop 的及时性由后续的栅栏检查兜底：等待期间收到 stop →
        # 进程 spawn 后立即被 SIGTERM，最多多等一个节拍周期。
        get_pacer().wait_interruptible(self.session)
        effective_timeout = timeout if timeout is not None else self._command_timeout()
        # 构造完整命令：profile_alias 已设 → 在子命令前插 ['--profile', <alias>]
        cmd: list[str] = [self._bin]
        if self.profile_alias:
            cmd += ["--profile", self.profile_alias]
        cmd += list(args)
        # 路由互斥：--profile 是主路由（账号域统一走此通道），
        # OPENCLI_CDP_ENDPOINT 仅在无 profile_alias 时注入（向后兼容默认 session）。
        # 双传会被 opencli v1.8.5 的 --profile 抢占，且 CDP env 对死端点静默回退默认 profile。
        proc_env = None
        if self.cdp_endpoint and not self.profile_alias:
            proc_env = {**os.environ, "OPENCLI_CDP_ENDPOINT": self.cdp_endpoint}
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=proc_env,
            )
        except FileNotFoundError:
            raise OpenCLIError(
                f"opencli 不可用：未找到命令 {self._bin!r}"
                "（请运行 npm install -g @jackwener/opencli 或在 .env 配置 OPENCLI_BIN 指向其绝对路径）"
            )
        if effective_task_id is not None:
            from app.services.task_registry import register, unregister
            register(effective_task_id, proc.pid, run_token=effective_run_token)
        try:
            try:
                self._assert_execution_active(enforce_execution)
            except Exception:
                self._kill_and_reap(proc)
                raise
            try:
                stdout, stderr = proc.communicate(timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                # ⚠️ 2026-11-07 修复挂死：kill 后二次 communicate() **必须带超时**。
                # 无超时的二次 communicate() 会永久阻塞——子进程虽已被 SIGKILL，
                # 但它的孙进程（node 派生的 opencli helper）仍持有 stdout/stderr 管道写端，
                # pipe 永远等不到 EOF → opencli 调用线程永挂 → composite_adapter 的
                # DOM 后台线程不退出 → 主线程 join 一直等 → 整个 celery worker 挂死
                # （现场：任务58 于 13:05:39 停摆，worker CPU 仅 28s 却占着 5h+）
                try:
                    stdout, stderr = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    # 管道仍被孙进程持有 → 放弃读取，直接丢弃
                    stdout, stderr = "", ""
                    try:
                        proc.stdout and proc.stdout.close()
                        proc.stderr and proc.stderr.close()
                    except Exception:  # noqa: BLE001
                        pass
                raise OpenCLITimeout(f'opencli 命令执行超过 {effective_timeout}s 被强制终止: {args}')
        finally:
            if effective_task_id is not None:
                from app.services.task_registry import unregister
                unregister(effective_task_id, run_token=effective_run_token)
        # 子进程可能由停止接口在另一进程中 kill。此时 -9 只是停止动作的结果，
        # 必须先重新读取任务所有权，避免把正常停止误写成 OpenCLIError/FAILED。
        self._assert_execution_active(enforce_execution)
        output = (stdout or "").strip()
        error_output = (stderr or "").strip() or output
        if proc.returncode and is_verification_required(f"{output}\n{error_output}"):
            self._preserve_browser_tab = True
            raise VerificationRequired("检测到小红书安全验证，请在 Chrome 完成后点击检测登录并继续")
        if proc.returncode == 77:
            raise AuthenticationRequired('请在 Chrome 登录小红书后重试')
        if proc.returncode == 75:
            # opencli 内部命令超时；提示用户调大 OPENCLI_BROWSER_COMMAND_TIMEOUT
            stderr_str = error_output
            raise OpenCLITimeout(
                f'opencli 内部命令超时（exit 75）：{stderr_str}；可调大 .env 中的 OPENCLI_BROWSER_COMMAND_TIMEOUT'
            )
        if proc.returncode:
            stderr_str = error_output
            # v2.x 的错误信息走 stdout 的 {"ok":false,"error":{...}} 信封，stderr 可能为空。
            # 从信封里取出可读信息，避免只抛一个空串。
            if not stderr_str:
                envelope_err = self._parse_v2_error(output)
                if envelope_err:
                    stderr_str = str(envelope_err.get("message") or envelope_err.get("code") or output)
            # opencli 在 url/参数为空时返回 "✖ Missing url"
            if 'Missing url' in stderr_str:
                raise OpenCLIError(
                    f'opencli 缺少 url 参数：{args}；请检查笔记/博主链接是否为空'
                )
            raise OpenCLIError(stderr_str)
        try:
            parsed = json.loads(output)
        except json.JSONDecodeError:
            return output
        # v2.x 成功输出统一为 {"ok":true,"data":<payload>}，剥掉信封交回裸 payload，
        # 与 v1.x 的裸值输出保持一致 —— 调用方（eval / tab list 等）无需感知版本差异。
        if isinstance(parsed, dict) and "ok" in parsed and "data" in parsed:
            if parsed.get("ok") is True:
                return parsed["data"]
            return parsed
        return parsed

    @staticmethod
    def _parse_v2_error(output: str) -> dict[str, Any] | None:
        """解析 v2 的 {ok:false,error:{...}} 信封；不是该结构返回 None。"""
        try:
            parsed = json.loads(output)
        except (json.JSONDecodeError, TypeError):
            return None
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            error = parsed.get("error")
            return error if isinstance(error, dict) else {"message": str(error)}
        return None

    def check_login(self, foreground: bool = False, timeout: int | None = None):
        """登录预检：经 browser <session> eval 读 localStorage.RWP_LOGIN_TOKEN.uid（2026-08-24 改）。

        之前用 ``xiaohongshu whoami`` 实测返回**硬编码假账号**「花卷的📷日常」(spec
        2026-08-24 §1.3 踩坑)。改读 ``RWP_LOGIN_TOKEN.uid`` —— 真小红书 SPA 的
        localStorage key,登出后被清空。

        Args:
            foreground: True 时拉起前台可见窗口,让用户扫码（API check-login 用）。
                       仅当 RWP_LOGIN_TOKEN 不存在时才有意义（提示用户去扫码）,
                       这里不强制拉前台——eval 是只读探测,不阻塞。
            timeout: 单次命令超时（秒）。诊断探测必须传短超时（≤10s），
                    否则 snapshot 会拖到 45s+ 超过前端 axios 10s 超时。
                    None = 用默认 _command_timeout()（150s）。
        """
        # RWP_LOGIN_TOKEN 是小红书 SPA 启动后才写入 localStorage 的 key,
        # 页面打开未加载完时拿不到。脚本直接读,失败由调用方决定是否重试。
        # 顺手探 hasRlt/hasAlt → 反风控能力指标（弱账号会有 hasRlt=false）
        eval_script = (
            "(function(){try{"
            "var raw=localStorage.getItem('RWP_LOGIN_TOKEN');"
            "if(!raw) return JSON.stringify({logged_in:false,reason:'no_token'});"
            "var p=JSON.parse(raw);"
            "return JSON.stringify({logged_in:true,uid:p.uid,expiredAt:p.expiredAt,"
            "hasAlt:!!localStorage.getItem('alt'),hasRlt:!!localStorage.getItem('rlt')});"
            "}catch(e){return JSON.stringify({logged_in:false,reason:'parse_err',err:String(e)});"
            "}})()"
        )
        # eval-first 设计（2026-09-03 简化）：直接 eval 读 localStorage，
        # - 返回 logged_in → 完事（1 条命令，1-2s，最快路径）
        # - 返回 parse_err（about:blank 等非小红书源，SecurityError 被 eval 内部 catch）
        #   → open 页面 + wait + 重 eval + close 我们开的 tab
        # - 返回 no_token（页面对但 SPA 未挂载完）→ 等 2s 重 eval
        # - 抛 OpenCLIError（如 No current window：所有 tab 已关，无页面上下文）
        #   → 同 parse_err，open 页面重 eval
        # 不再用 state 预检（省 1-3s，且少一条命令）。
        # open 的 tab **保留不关**：作为账号常驻小红书页，后续检测 eval 直接命中，
        # 避免反复开关 tab（2026-09-04 现场：close 导致 Chrome 零页面 → No current window 循环）。
        eval_timeout = max(1, (timeout or 8) - 3) if timeout is not None else None
        # 诊断探测（timeout≤8）时 wait 缩短到 1s；抓取任务用默认 2s
        wait_seconds = "1" if timeout is not None and timeout <= 8 else "2"

        def _open_page_and_wait() -> None:
            # foreground：确保有活动窗口（No current window 场景需要建立页面上下文），
            # 且用户本就要在登录页扫码
            # 打开账号 session 的页面（不是默认 session），foreground=True 时拉前台
            window_mode = "foreground" if foreground else "background"
            self.run(self._browser_args("open", self.settings.xhs_login_url, "--window", window_mode), timeout=timeout)
            self.run(self._browser_args("wait", "time", wait_seconds), timeout=timeout)

        # 2026-11-10：探测后清理**本次打开的空白页**。
        # 背景：eval 在 about:blank 上失败 → _open_page_and_wait() 开新页；按 2026-09-04
        # 的设计「open 的 tab 保留不关」→ 每次探测都留下 1 个 tab，仪表盘启动时
        # 累积成 6-10 个空白页（实测 9223 有 8 个 tab 里 7 个空白）。
        # 现在：探测路径结束后关掉多余的空白页，保留小红书页作为常驻页。
        def _cleanup_blank_tabs_after_probe() -> None:
            try:
                from app.services.profile_probe import close_blank_tabs

                if self.cdp_endpoint:
                    close_blank_tabs(self.cdp_endpoint)
            except Exception as exc:  # noqa: BLE001 - 清理失败不影响探测结果
                logger.debug("探测后清理空白页失败: %s", exc)

        try:
            try:
                raw = self.run(self._browser_args("eval", eval_script), timeout=eval_timeout)
                # parse_err = 页面不在小红书源（about:blank 或其他）→ 打开页面再读
                if isinstance(raw, dict) and raw.get("reason") == "parse_err":
                    _open_page_and_wait()
                    raw = self.run(self._browser_args("eval", eval_script), timeout=eval_timeout)
                elif isinstance(raw, dict) and raw.get("reason") == "no_token":
                    # no_token = 页面对但 SPA 未挂载完 → 等 2s 重 eval 一次
                    self.run(self._browser_args("wait", "time", "2"), timeout=timeout)
                    raw = self.run(self._browser_args("eval", eval_script), timeout=eval_timeout)
            except OpenCLIError as exc:
                # No current window（所有 tab 已关 / 零窗口坏实例）→ open 也不可靠，
                # 转为登录异常，让用户点「扫码登录」走 open_login 的健康检查+重启链路
                raise AuthenticationRequired(
                    '浏览器实例状态异常（无可用页面），请点「扫码登录」重启 Chrome 实例后重新登录'
                ) from exc
        except OpenCLITimeout as exc:
            # 扩展未响应 / 页面未打开过 SPA → 同归为未登录
            raise AuthenticationRequired(
                '小红书登录检查超时：可能未登录或 session 未打开小红书页面,'
                '请打开小红书并完成扫码后点击「继续抓取」'
            ) from exc
        # run() 解析失败时返字符串,解析成功时返 dict
        # 2026-11-10：探测结束 → 清理本次可能开出的空白页（避免累积无用窗口）
        _cleanup_blank_tabs_after_probe()
        if isinstance(raw, dict):
            # 兼容:把 uid 映射成 user_id（与 fetch_my_user_id 输出同名,调用方少一层 .get("uid")）
            if "uid" in raw and "user_id" not in raw:
                raw = {**raw, "user_id": raw["uid"]}
            # 校验 expiredAt：小红书 SPA 返回的 token 是带过期时间的，仅靠"有 token"判登录不可靠
            # （任务 47 2026-09-14 实测：token 过期后仍 logged_in=true → SECURITY_BLOCK）
            if raw.get("logged_in") is True:
                expired_at = raw.get("expiredAt")
                expired_reason = _is_token_expired(expired_at)
                if expired_reason:
                    return {**raw, "logged_in": False, "reason": expired_reason, "user_id": None}
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    if "uid" in parsed and "user_id" not in parsed:
                        parsed = {**parsed, "user_id": parsed["uid"]}
                    if parsed.get("logged_in") is True:
                        expired_at = parsed.get("expiredAt")
                        expired_reason = _is_token_expired(expired_at)
                        if expired_reason:
                            return {**parsed, "logged_in": False, "reason": expired_reason, "user_id": None}
                    return parsed
                return {"logged_in": False, "reason": "eval_unexpected_type"}
            except Exception:
                return {"logged_in": False, "reason": "eval_unparseable"}
        return {"logged_in": False, "reason": "unexpected_payload"}

    def fetch_my_user_id(self) -> str | None:
        """从浏览器 localStorage.RWP_LOGIN_TOKEN.uid 提取当前登录账号的 user_id。

        2026-08-24 改:从 USER_INFO.userId（实测不存在于真实小红书 SPA）改为
        RWP_LOGIN_TOKEN.uid —— 小红书 SPA 登录挂载后写入 localStorage 的真实 key,
        登出后被清空。24 位 hex。

        行为：
        - 成功 → 返回 user_id 字符串
        - RWP_LOGIN_TOKEN 不存在 / 未登录 / CDP 关闭 / 解析失败 → 返回 None（不抛错）
        """
        # RWP_LOGIN_TOKEN.uid 直接是字符串,不加 JSON.stringify → opencli 把 stdout
        # 当 JSON 解析,字符串会被 json.loads 成 Python str。
        eval_script = (
            "(function(){try{"
            "var raw=localStorage.getItem('RWP_LOGIN_TOKEN');"
            "if(!raw) return '';"
            "return (JSON.parse(raw)||{}).uid||'';"
            "}catch(e){return '';}"
            "})()"
        )
        try:
            raw = self.run(self._browser_args("eval", eval_script))
        except (OpenCLITimeout, OpenCLIError) as exc:
            logger.info("fetch_my_user_id eval 失败,跳过 user_id 落库: %s", exc)
            return None
        if raw is None or raw == "":
            return None
        if isinstance(raw, str):
            user_id = raw.strip().strip('"').strip()
        else:
            user_id = str(raw).strip()
        if not user_id:
            return None
        # 启发式:小红书 user_id 是 24 位 hex;允许 hex / 字母数字 / 长度 16~64
        if not (16 <= len(user_id) <= 64) or not re.match(r"^[A-Za-z0-9]+$", user_id):
            logger.info("fetch_my_user_id 拿到非用户 ID 格式 (%r),跳过", user_id)
            return None
        return user_id
    @staticmethod
    def normalize_note(value:Any)->dict[str,Any]:
        if isinstance(value,dict): return value
        if isinstance(value,list) and all(isinstance(row,dict) and 'field' in row for row in value):
            return {str(row['field']):row.get('value') for row in value}
        raise OpenCLIError(f'unexpected note response: {type(value).__name__}')
    def _click_filter_option(self,text:str) -> None:
        target=json.dumps(text,ensure_ascii=False)
        script=f"""(() => {{ const targetText={target}; const span=[...document.querySelectorAll('.filter .tags span')].find(e=>e.textContent?.trim()===targetText); const option=span?.closest('.tags'); if(!option) return false; option.click(); return true }})()"""
        if not self.run(self._browser_args('eval',script)): raise OpenCLIError(f'filter option not found: {text}')

    # 页面处于小红书安全验证时，页面被重定向到验证页 → 目标元素不存在。
    # DOM click 不会抛错（只会返回 false），所以必须显式探测验证信号，
    # 否则任务不会熔断，用户看不到「请完成验证」提示。
    _VERIFY_PROBE_JS = """(() => {
      const t = document.body?.innerText || '';
      const head = t.slice(0, 2000);
      if (/安全验证|请完成验证|扫码验证|异常访问验证|captcha|访问频繁/i.test(head)) return true;
      return false;
    })()"""

    def _assert_not_verification(self) -> None:
        """页面若处于安全验证态 → 抛 VerificationRequired（保留 tab 供人工处理）。"""
        try:
            hit = self.run(self._browser_args('eval', self._VERIFY_PROBE_JS))
        except Exception:
            return
        if hit:
            self._preserve_browser_tab = True
            raise VerificationRequired("检测到小红书安全验证，请在 Chrome 完成后点击检测登录并继续")

    def _open_filter_panel(self) -> None:
        """打开小红书搜索页的筛选面板。

        2026-11-05 改为 DOM click（eval 触发 element.click()）而非 opencli 的原生 click：
        opencli v2 的原生输入走 CDP 合成事件，会先检查 `document.visibilityState`，
        非 'visible' 直接抛 "Native input requires a visible browser page; input was not dispatched."。
        多 session 并存或 tab 处于后台时 visibilityState 恒为 'hidden' → 原生 click 必挂。
        DOM click 走元素自身的事件绑定，不受 visibilityState 影响（已实测：
        后台 tab 上点击后 optionExists=true，8 个筛选项可读）。

        代价：DOM click 不会像原生 click 那样在验证页上抛错 → 必须先用
        _assert_not_verification() 显式探测验证态，否则任务不会熔断。
        """
        probe="""(() => { const optionExists=[...document.querySelectorAll('.filter .tags span')].some(e=>e.textContent?.trim()==='最新'); return optionExists })()"""
        open_script="""(() => { const e=document.querySelector('.search-layout__top .filter'); if(!e) return false; e.click(); return true })()"""
        for _ in range(3):
            self._assert_not_verification()
            self.run(self._browser_args('eval',open_script))
            self.run(self._browser_args('wait','time','1'))
            if self.run(self._browser_args('eval',probe)): return
        raise OpenCLIError('filter option not found: 最新')
    def search_recent(self,query:str,recent_filter:str='一周内')->list[dict[str,Any]]:
        """按关键词 + 时间范围搜索小红书笔记。

        2026-11-05 双路径：适配器命令优先（快），browser+eval 兜底（兼容）。
        - 适配器 `opencli xiaohongshu search`：1 条命令出结构化数据（含 published_at），
          实测 3.35s / 10.6KB；原 browser+eval 组合 17.97s / 35.9KB → 5.4x 快、省 70% 输出。
          同时请求数更少 → 更不容易触发风控。
        - browser+eval 路径保留：适配器版本变化或小红书改版时仍能工作。
        """
        if not query or not query.strip():
            raise OpenCLIError(f'search_recent: 查询关键词为空（query={query!r}）')
        # 前端文案 "当天" 对应小红书的 "一天内"（搜索面板无"当天"按钮）
        _FILTER_ALIAS = {'当天': '一天内'}
        actual_filter = _FILTER_ALIAS.get(recent_filter, recent_filter)
        # opencli search 的 --publish-time 取值与前端文案不同，需映射
        _PUBLISH_TIME = {'不限': 'anytime', '当天': 'day', '一天内': 'day',
                         '一周内': 'week', '半年内': 'half-year'}
        publish_time = _PUBLISH_TIME.get(actual_filter)
        try:
            if publish_time:
                try:
                    items = self._search_via_adapter(query, publish_time)
                    if items:
                        return items[:self.settings.xhs_search_target_count]
                    logger.info('search_recent: 适配器返回空，回退 browser+eval')
                except (AuthenticationRequired, VerificationRequired):
                    # 验证中断 / 未登录 = 人工介入节点，不能吞掉也不能回退
                    # （回退只会换个路径再撞一次风控，最后报出误导性的错误）
                    raise
                except (OpenCLIError, OpenCLITimeout) as exc:
                    logger.warning('search_recent: 适配器路径失败（%s），回退 browser+eval', exc)
            return self._search_via_browser(query, recent_filter, actual_filter)
        finally:
            # 无论哪条路径、无论成功还是抛异常，都要清理本次占用的 Chrome 标签页
            # （适配器命令同样会开 tab；异常中断时若不清理会留下孤儿 tab）。
            # ⚠️ 验证中断时 _preserve_browser_tab=True → _close_browser_tab 会跳过关闭，
            # 保留 tab 让用户在 Chrome 里扫码（2026-11-06 实测风控时确认此行为）。
            self._close_browser_tab()

    def _search_via_adapter(self, query: str, publish_time: str) -> list[dict[str, Any]]:
        """走 opencli xiaohongshu search 适配器（快路径）。"""
        limit = max(self.settings.xhs_search_target_count, 20)
        raw = self.run([
            'xiaohongshu', 'search', query,
            '--limit', str(limit),
            '--publish-time', publish_time,
        ])
        if not isinstance(raw, list):
            return []
        items: list[dict[str, Any]] = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            title = str(row.get('title') or '').strip()
            url = str(row.get('url') or '').strip()
            if not title or not url:
                continue
            items.append({
                'title': title,
                'url': url,
                'published_text': str(row.get('published_at') or '').strip(),
                # 2026-11-10：opencli search 输出列含 likes（DOM 文本，可能是 "1.2万"）。
                # 原先被丢弃 → 搜索阶段无法做点赞阈值前置过滤，只能下载详情后才判，
                # 白白多打 N 次详情 + 图片请求（风控主因之一）。这里透传原始文本。
                'likes_raw': row.get('likes'),
            })
        return items

    def _search_via_browser(self, query: str, recent_filter: str, actual_filter: str) -> list[dict[str, Any]]:
        """browser + eval 路径（兜底，兼容适配器不可用时）。

        tab 清理由 search_recent 的 finally 统一负责（两条路径共用，避免重复 close）。
        """
        self.check_login(); url=f'https://www.xiaohongshu.com/search_result?keyword={quote_plus(query)}'
        self.run(self._browser_args('open',url,'--window','background'))
        self.run(self._browser_args('wait','time','2'))
        self._open_filter_panel(); self._click_filter_option('最新')
        if recent_filter != '不限': self._click_filter_option(actual_filter)
        self.run(self._browser_args('wait','time','2'))
        script=r"""(() => Array.from(document.querySelectorAll('section')).map(s => { const links=[...s.querySelectorAll('a[href*="/search_result/"]')]; const title=s.querySelector('a[href*="/search_result/"] span')?.textContent?.trim(); const time=[...s.querySelectorAll('div')].map(x=>x.textContent?.trim()).find(x=>/^(\d+分钟前|\d+小时前|\d+天前|\d{2}-\d{2})$/.test(x||'')); return title&&links[0]?{title,url:new URL(links[0].getAttribute('href'),location.origin).href,published_text:time||''}:null }).filter(Boolean))()"""
        previous=0; stagnant=0; items=[]
        for _ in range(self.settings.xhs_search_scroll_max_rounds+1):
            items=self.run(self._browser_args('eval',script)) or []
            if len(items)>=self.settings.xhs_search_target_count: break
            stagnant=stagnant+1 if len(items)<=previous else 0
            if stagnant>=self.settings.xhs_scroll_stagnant_rounds: break
            previous=len(items)
            self._human_scroll_down()
        return items[:self.settings.xhs_search_target_count]

    def _human_scroll_down(self) -> None:
        """拟人化下拉：随机高度 + 随机间隔（2026-11-10 新增）。

        旧行为是固定 `--amount 800` + `wait time 1`，纯机械节奏易被风控识别。
        现在：
        - 高度在 [xhs_scroll_pixels_min, xhs_scroll_pixels_max] 内随机（默认 400~1200px）
        - 间隔在 [xhs_scroll_delay_min_seconds, xhs_scroll_delay_max_seconds] 内随机（默认 0.6~2.5s）
        - 每次滚动前随机等待（模拟"看一会儿再滑"），滚动后 short settle
        """
        import random as _random
        pixels_min = max(120, int(getattr(self.settings, "xhs_scroll_pixels_min", 400)))
        pixels_max = max(pixels_min, int(getattr(self.settings, "xhs_scroll_pixels_max", 1200)))
        delay_min = max(0.2, float(getattr(self.settings, "xhs_scroll_delay_min_seconds", 0.6)))
        delay_max = max(delay_min, float(getattr(self.settings, "xhs_scroll_delay_max_seconds", 2.5)))
        amount = _random.randint(pixels_min, pixels_max)
        # 滚动前随机停顿（主力延迟，模拟阅读）
        delay = _random.uniform(delay_min, delay_max)
        time.sleep(delay)
        self.run(self._browser_args('scroll', 'down', '--amount', str(amount)))
        # 滚动后短暂 settle，让懒加载内容渲染
        time.sleep(_random.uniform(0.2, 0.6))

    def _scroll_detail_page(self, url: str) -> None:
        """详情页拟人化下拉（2026-11-10 激活 xhs_detail_scroll_max_rounds 死配置）。

        背景：详情页图片是懒加载的，不下拉时后几张图可能未渲染 → OCR 缺页。
        做法：open tab → 随机轮数下拉（每轮随机高度/间隔）→ 轮数用尽或停滞即停。
        注意：tab 清理仍由调用方（note()/download()）的 finally 统一负责。
        """
        max_rounds = int(getattr(self.settings, "xhs_detail_scroll_max_rounds", 8) or 0)
        if max_rounds <= 0:
            return
        stagnant = 0
        previous = 0
        for _ in range(max_rounds):
            # 用 eval 数当前页图片数量作为"新增内容"信号
            count_raw = self.run(self._browser_args(
                'eval',
                'document.querySelectorAll("img[src], img[data-src]").length',
            ))
            try:
                count = int(str(count_raw).strip().strip('"')) if count_raw else 0
            except (ValueError, TypeError):
                count = 0
            stagnant = stagnant + 1 if count <= previous else 0
            previous = count
            if stagnant >= self.settings.xhs_scroll_stagnant_rounds:
                break
            self._human_scroll_down()


    @staticmethod
    def _convert_to_explore_url(url: str) -> str:
        """把 /user/profile/{uid}/{nid}?xsec_token=... 改写成 /explore/{nid}?xsec_token=...

        小红书对 /user/profile/ 路径的笔记详情页 SECURITY_BLOCK（2026-09-12 实测），
        /explore/ 路径正常。保留 query string（含 xsec_token）。
        """
        match = re.match(
            r'^(https?://[^/]+)/user/profile/[^/?]+/([^/?]+)(\?.*)?$',
            url,
        )
        if not match:
            return url
        base, note_id, query = match.group(1), match.group(2), match.group(3) or ''
        return f'{base}/explore/{note_id}{query}'

    def note(self,url:str)->dict[str,Any]:
        if not url or not url.strip():
            raise OpenCLIError(f'note: 笔记 url 为空，无法抓取详情')
        url = self._convert_to_explore_url(url)
        self.check_login()
        try:
            # 不再显式 `browser open + wait + scroll`：xiaohongshu note 是 Browser:yes 命令
            # 自带开 tab + 抓详情 + 关 tab（--keep-tab 默认 false）。显式 open 会与它内部
            # 开的 tab 共存 → canvas 2026-09-14 实测的"打开两次 tab"问题。
            # 懒加载兜底交给 download() 的轮询机制（opencli download 命令也会自带开 tab）。
            return self.normalize_note(self.run(['xiaohongshu','note',url,'-f','json','--window','background','--trace','retain-on-failure']))
        finally:
            self._close_browser_tab()
    def blogger_notes(self, username: str, profile_url: str = "") -> list[dict[str,Any]]:
        """博主笔记抓取：通过 user 命令拿带 xsec_token 的完整 URL。

        Args:
            username: 博主的用户名（返回结果中使用）
            profile_url: 博主主页 URL，从中提取 user-id（必填）

        Returns:
            list of {"title": str, "url": str, "author": str}，url 必须带 xsec_token

        Raises:
            OpenCLIError: xsec_token 注入失败（重试 3 次仍全缺）时抛错，避免静默返 0。
        """
        if not profile_url or not profile_url.strip():
            raise OpenCLIError(f'blogger_notes: profile_url 为空，跳过该博主')
        match = re.search(r'/user/profile/([^/?]+)', profile_url)
        if not match:
            raise OpenCLIError(f'blogger_notes: 无法从 profile_url 提取 user-id: {profile_url}')
        user_id = match.group(1)
        self.check_login()
        # 先打开博主主页（about:blank 状态下 xiaohongshu user 会被小红书风控拒绝）
        self.run(self._browser_args('open', profile_url, '--window', 'background'))
        self.run(self._browser_args('wait', 'time', '2'))

        notes: list[dict[str, Any]] = []
        last_total = 0
        last_without_token = 0
        # 最多重试 3 次（首次 + 2 次重试），让 opencli 有机会在 tab 暖好后注入 xsec_token
        for attempt in range(1, 4):
            results = self.run(['xiaohongshu', 'user', user_id, '-f', 'json', '--window', 'background', '--trace', 'retain-on-failure']) or []
            notes = []
            without_token = 0
            for item in results:
                url = (item.get('url') or '').strip()
                if not url:
                    continue
                if 'xsec_token' not in url:
                    without_token += 1
                    continue
                notes.append({
                    'title': (item.get('title') or '博主笔记').strip(),
                    'url': url,
                    'author': username.strip() if username else '',
                    # 2026-11-10：opencli user 输出列含 likes → 供搜索阶段前置过滤
                    'likes_raw': item.get('likes'),
                })
            last_total = len(results)
            last_without_token = without_token
            logger.warning(
                "blogger_notes user_id=%s attempt=%d total=%d with_token=%d without_token=%d",
                user_id, attempt, last_total, len(notes), without_token,
            )
            if notes:
                break
            # 0 条带 token：可能是风控 / token 未注入 → 等长一点再重试
            if attempt < 3:
                self.run(self._browser_args('wait', 'time', '3'))

        if not notes:
            # 区分"博主真没笔记"和"抓不到"：opencli 返回 0 条时不报错；返回 N 条但全没 token 视为抓取失败
            if last_total > 0 and last_without_token == last_total:
                raise OpenCLIError(
                    f'blogger_notes: opencli 返回 {last_total} 条但全部缺少 xsec_token，'
                    f'user_id={user_id} profile_url={profile_url}。'
                    f'可能是被风控拒绝 / xsec_token 注入失败。'
                )
            # opencli 真的返回 0 条 —— 博主本身可能没笔记，正常返回空
            return []
        return notes[:self.settings.xhs_search_target_count]
    def download(self,url:str,output_dir:Path,*,settle_timeout:float=30.0)->list[Path]:
        if not url or not url.strip():
            raise OpenCLIError(f'download: 笔记 url 为空，无法下载图片')
        url = self._convert_to_explore_url(url)
        self.check_login(); output_dir.mkdir(parents=True,exist_ok=True)
        before={path.resolve() for path in output_dir.rglob('*') if path.is_file()}
        self.run(['xiaohongshu','download',url,'--output',str(output_dir),'-f','json','--window','background','--trace','retain-on-failure'])
        # 2026-11-10：详情页拟人化下拉（激活 xhs_detail_scroll_max_rounds 死配置）。
        # 动机：详情页图片懒加载，不下拉时后几张图可能未渲染 → opencli download 只拿到
        # 部分图 → OCR 缺页。下拉既补全懒加载，又注入拟人行为（随机高度/间隔）。
        # 失败不阻断下载主流程（滚动只是增强，不是必需）。
        try:
            self._scroll_detail_page(url)
        except Exception as exc:  # noqa: BLE001 - 滚动失败不影响已下载文件
            self._warn(f"详情页下拉失败（忽略）: {exc}")
        # opencli download 异步落盘：命令返回后文件可能仍在写入（2026-09-14 任务47 实测，
        # 图片 mtime 与适配器扫描同一秒 → 扫空误报）。轮询直到数量稳定或超时。
        # 注：下面的 time.sleep(1) 是**本地文件系统轮询**间隔，不是出站请求间隔。
        # opencli 子进程内部对小红书的请求由 opencli 自己控制，外层只能控制
        # 「调用 download 命令」的频率 —— 该调用已通过 run() 过全局节拍器。
        suffixes={'.jpg','.jpeg','.png','.webp','.bmp'}
        def _new_files()->list[Path]:
            return sorted(p for p in output_dir.rglob('*') if p.is_file() and p.resolve() not in before and p.suffix.lower() in suffixes)
        deadline=time.monotonic()+max(settle_timeout,0)
        new_files=_new_files()
        last_count=len(new_files)
        while time.monotonic()<deadline:
            time.sleep(1)
            new_files=_new_files()
            if new_files and len(new_files)==last_count:
                break  # 连续两次扫描数量一致 → 落盘完成
            last_count=len(new_files)
        return new_files


def _is_token_expired(expired_at) -> str | None:
    """判断 token 是否已过期或缺失 expiredAt；返 None 表示未过期，否则返 reason 字符串。

    expired_at 可能是毫秒时间戳（小红书 SPA 返回的 expiredAt 是 ms）也可能是 ISO 字符串。
    无 expiredAt 字段 → 保守判 token_expired_unknown（任务 47 2026-09-14 实测：过期 token 仍被判登录）。
    """
    if expired_at is None:
        return "token_expired_unknown"
    expiry_dt = None
    try:
        if isinstance(expired_at, (int, float)):
            expiry_dt = datetime.fromtimestamp(
                expired_at / 1000.0 if expired_at > 1e12 else expired_at,
                tz=timezone.utc,
            )
        elif isinstance(expired_at, str):
            text = expired_at.strip()
            if not text:
                return "token_expired_unknown"
            try:
                expiry_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                try:
                    expiry_dt = datetime.fromtimestamp(
                        float(text) / 1000.0 if float(text) > 1e12 else float(text),
                        tz=timezone.utc,
                    )
                except (ValueError, TypeError):
                    return "token_expired_unknown"
    except (ValueError, TypeError, OSError):
        return "token_expired_unknown"
    if expiry_dt is None:
        return "token_expired_unknown"
    # 小红书 token 实际有效期远小于脚本申报值；提前 24h 判过期避免抓取中段才发现
    if datetime.now(timezone.utc) >= expiry_dt - timedelta(hours=24):
        return "token_expired"
    return None
