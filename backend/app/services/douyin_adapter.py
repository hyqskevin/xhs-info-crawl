"""抖音采集适配器（opencli douyin 通道）。

关联改造: 2026-11-05 抖音采集扩充（任务 8）

设计：
- 复用 opencli 的 `douyin` 命令族（search / user-videos / whoami / login），
  与小红书 OpenCLIAdapter 同一子进程通道与 profile 路由（账号级隔离）。
- 与 OpenCLIAdapter 鸭子类型兼容（crawl_task 的 adapter 工厂可直接注入），
  因此可直接包进 CompositeXhsAdapter 的回退框架（当前抖音仅有 opencli 单通道；
  API 直连通道见 docs，需 a_bogus 签名，暂不做——维护成本高、opencli 已够用）。
- 数据契约对齐 notes.py 消费侧：
  - search_recent → [{"title","url","published_text"}]（url 无 xsec_token 概念，
    platform_note_id 用 aweme_id，note_identity.extract_platform_note_id 需兼容 /video/<id>）
  - note(url) → {"title","content","like_count",...}（video 无正文 desc 即标题，
    content 置空会触发空详情熔断 → 用 desc + 热门评论拼接填充）
  - download(url, dir) → 下载视频封面帧（PaddleOCR 可处理图片；视频本体不下载）

⚠️ 抖音视频是视频不是图文：现有流水线按「图片 OCR」设计。本适配器抓
视频封面帧 + 评论作为 OCR 输入，活动信息多在标题/评论里，LLM 抽取链路复用。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from app.services.crawler import AuthenticationRequired, OpenCLIError, OpenCLITimeout
from app.services.douyin_dom_channel import CdpDomError, DouyinDomChannel
from app.services.global_request_pacer import get_pacer

logger = logging.getLogger(__name__)


class DouyinAdapter:
    """opencli douyin 通道适配器（鸭子类型兼容 OpenCLIAdapter）。"""

    def __init__(
        self,
        settings,
        session: str = "douyin-crawler",
        cdp_endpoint: str | None = None,
        profile_alias: str | None = None,
    ) -> None:
        self.settings = settings
        self.session = session
        self.cdp_endpoint = cdp_endpoint
        self.profile_alias = profile_alias
        self._bin = (getattr(settings, "opencli_bin", None) or "opencli").strip() or "opencli"
        self._current_task_id: int | None = None
        self._current_run_token: str | None = None
        self._execution_guard: Callable[[], None] | None = None
        self._warning_sink: Callable[[str], None] | None = None
        # opencli 浏览器命令超时（秒）：抖音页渲染慢，默认 120
        self._browser_timeout = int(getattr(settings, "douyin_browser_command_timeout", 120) or 120)
        # 搜索结果缓存：url → 元数据。note() 需要详情，但抖音没有单视频详情命令
        # （只有 user-videos 列表），搜索时拿到的 desc/author/likes 先缓存下来。
        self._search_cache: dict[str, dict[str, Any]] = {}
        # DOM 兜底通道（opencli browser）：拿发布时间等页面独有信息。
        # 抖音两条路径都是 opencli 子进程 → 必须串行，不能并发
        # （并发跑两个 opencli 会撞 npm symlink 竞态，2026-11-06 实测）。
        self._dom = DouyinDomChannel(
            cdp_endpoint=cdp_endpoint,
            timeout=self._browser_timeout,
            session=f"{session or 'douyin'}-dom",
            opencli_bin=self._bin,
        )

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
        self._execution_guard = execution_guard
        self._warning_sink = warning_sink

    def _warn(self, message: str) -> None:
        try:
            if self._warning_sink is not None:
                self._warning_sink(message)
            else:
                logger.warning(message)
        except Exception:  # noqa: BLE001
            logger.exception("warning sink failed")

    def _assert_execution_active(self) -> None:
        if self._execution_guard is not None:
            self._execution_guard()

    def run(self, args: list[str], *, timeout: int | None = None, **_kwargs) -> Any:
        """执行 opencli 子进程命令（与 OpenCLIAdapter.run 语义对齐，精简版）。

        **_kwargs 吸收 OpenCLIAdapter 专属参数（enforce_execution/task_id 等），
        open_account_login 等共享路径传入时不炸。"""
        # 2026-11-26（红线 #1 修复）：抖音通道也走全局节拍器。
        # 此前 DouyinAdapter 自实现 run()，没有过 pacer → 抖音通道与小红书通道
        # 不共享速率线，从同机同 IP 高频出站会被识别为机器行为。
        # 与 OpenCLIAdapter.run 一致：不传 guard（执行栅栏契约由 spawn 前/后两处承担）。
        get_pacer().wait_interruptible(self.session)
        cmd: list[str] = [self._bin]
        # 抖音账号一律走 CDP 端点路由，不用 --profile：
        # Browser Bridge 的 profile（xhs 账号绑定的 dapsmxcw 等）并未登录抖音，
        # 传 --profile 会命中 BROWSER_CONNECT（ok:false）。CDP 端点由 ChromePool
        # 按账号启动，登录态天然隔离（2026-11-05 实测）。
        cmd += list(args)
        effective_timeout = timeout or 150
        proc_env = None
        if self.cdp_endpoint:
            proc_env = {**os.environ, "OPENCLI_CDP_ENDPOINT": self.cdp_endpoint}
        # 抖音搜索页 JS 渲染慢，opencli 默认浏览器命令超时 30s 不够
        # （2026-11-05 实测：30s → "did not render result cards"；
        #  120s → 正常返回）。抖音通道统一提到 120s。
        env_extra = {"OPENCLI_BROWSER_COMMAND_TIMEOUT": str(self._browser_timeout)}
        proc_env = {**(proc_env or os.environ), **env_extra}
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=proc_env
        )
        try:
            stdout, stderr = proc.communicate(timeout=effective_timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            raise OpenCLITimeout(f"opencli douyin 超时 {effective_timeout}s: {args}") from None
        output = (stdout or "").strip()
        if proc.returncode == 66:  # EMPTY_RESULT
            return []
        if proc.returncode:
            raise OpenCLIError((stderr or output or f"exit {proc.returncode}").strip())
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return output

    def close_session(self) -> bool:
        return True  # 抖音命令自带 tab 管理，无持久 session

    def logout(self) -> bool:
        return True

    # ── 登录态 ───────────────────────────────────────────────────

    def check_login(self, foreground: bool = False, timeout: int | None = None) -> dict[str, Any]:
        # douyin whoami 实测 ~17s（冷启动开浏览器 tab），30s 会超时 → 默认 90s
        try:
            raw = self.run(["douyin", "whoami", "-f", "json"], timeout=timeout or 90)
        except OpenCLIError as exc:
            raise AuthenticationRequired(f"抖音登录检查失败: {exc}") from exc
        # opencli v2 输出 {"ok":true,"data":{...}} 信封，v1 是裸对象 → 统一解包
        payload = raw.get("data") if isinstance(raw, dict) and "data" in raw else raw
        if isinstance(payload, list) and payload:
            row = payload[0]
            return {"logged_in": True, "user_id": str(row.get("uid") or row.get("id") or ""), "nickname": row.get("nickname")}
        if isinstance(payload, dict):
            if payload.get("logged_in") or payload.get("id"):
                return {
                    "logged_in": True,
                    "user_id": str(payload.get("id") or payload.get("uid") or ""),
                    "nickname": payload.get("username") or payload.get("nickname"),
                }
        return {"logged_in": False, "reason": "douyin_not_logged_in"}

    def fetch_my_user_id(self) -> str | None:
        try:
            raw = self.check_login()
            uid = raw.get("user_id") or ""
            return str(uid) if uid else None
        except Exception:  # noqa: BLE001
            return None

    # ── 搜索 ─────────────────────────────────────────────────────

    def search_recent(self, query: str, recent_filter: str = "一周内") -> list[dict[str, Any]]:
        """关键词搜索。opencli douyin search 返回 rank/desc/author/url/plays/likes/comments/shares。

        recent_filter 在抖音通道不生效（opencli 无时间窗参数），返回全部结果，
        由下游 published_at/抽取阶段过滤。

        ⚠️ 抖音 search 端点有短时风控：连续调用后返回 COMMAND_EXEC
        （did not render result cards within the timeout），冷却约 30s 后恢复。
        这里做指数退避重试；仍失败则抛错交由上层（组合适配器/任务熔断）处理。
        """
        if not query or not query.strip():
            raise OpenCLIError(f"search_recent: 查询关键词为空（query={query!r}）")
        self._assert_execution_active()
        target = getattr(self.settings, "xhs_search_target_count", 50)
        limit = min(target, 30)  # opencli 上限 30
        attempts = 3
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            self._assert_execution_active()
            try:
                rows = self.run(
                    ["douyin", "search", query.strip(), "--limit", str(limit), "-f", "json"],
                    timeout=self._browser_timeout + 60,
                )
            except AuthenticationRequired:
                raise
            except OpenCLIError as exc:
                last_error = exc
                msg = str(exc)
                render_timeout = "did not render result cards" in msg or "COMMAND_EXEC" in msg
                if attempt < attempts and render_timeout:
                    # 兜底退避（正常情况下不会触发：超时根因是浏览器超时，已内建 120s）
                    backoff = 15 * attempt
                    logger.warning(
                        "douyin search 渲染超时（第 %d/%d 次），%ds 后重试：%s",
                        attempt, attempts, backoff, msg[:120],
                    )
                    time.sleep(backoff)
                    continue
                raise OpenCLIError(f"抖音搜索失败: {exc}") from exc
            results: list[dict[str, Any]] = []
            for row in self._rows(rows):
                url = (row.get("url") or "").strip()
                if not url:
                    continue
                meta = {
                    "title": (row.get("desc") or "").strip(),
                    "author": row.get("author", ""),
                    "like_count": row.get("likes"),
                    "comment_count": row.get("comments"),
                    "share_count": row.get("shares"),
                }
                self._search_cache[url] = meta
                results.append({
                    "title": meta["title"],
                    "url": url,
                    "published_text": "",  # opencli 不返回时间，由详情阶段补
                    "author": meta["author"],
                    "like_count": meta["like_count"],
                    "comment_count": meta["comment_count"],
                    "share_count": meta["share_count"],
                })
            return results
        raise OpenCLIError(f"抖音搜索失败（重试 {attempts} 次）: {last_error}")

    # ── 详情 / 博主笔记 ─────────────────────────────────────────

    @staticmethod
    def _extract_aweme_id(url: str) -> str | None:
        m = re.search(r"/video/(\d+)", url or "")
        return m.group(1) if m else (url if url and url.isdigit() else None)

    @staticmethod
    def _rows(payload: Any) -> list[dict]:
        """统一解包 opencli 输出：裸数组 或 {"ok":true,"data":[...]}。"""
        if isinstance(payload, list):
            return [r for r in payload if isinstance(r, dict)]
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, list):
                return [r for r in data if isinstance(r, dict)]
        return []

    def _sec_uid_or_default(self) -> str:
        """user-videos 需要 sec_uid。

        opencli 的 douyin user-videos 接受 sec_uid；这里用 settings 里配置的
        抖音 sec_uid（未配置时用当前登录账号自己的 sec_uid 兜底 —— opencli
        对本人主页可解析）。
        """
        sec_uid = (getattr(self.settings, "douyin_sec_uid", None) or "").strip()
        if sec_uid:
            return sec_uid
        return getattr(self.settings, "douyin_default_sec_uid", "") or self._self_sec_uid()

    def _self_sec_uid(self) -> str:
        """取当前登录账号的 sec_uid（profile 命令返回里可能带）。"""
        try:
            rows = self.run(["douyin", "profile", "-f", "json"], timeout=60)
        except OpenCLIError:
            return ""
        if isinstance(rows, list) and rows:
            row = rows[0]
            return str(row.get("sec_uid") or row.get("secUid") or "")
        if isinstance(rows, dict):
            return str(rows.get("sec_uid") or rows.get("secUid") or "")
        return ""

    # 页面脚本：一次 eval 同时取「发布时间」文本与页面标题
    # 返回 JSON 字符串 {"published_at":"2026-10-15 15:29","title":"..."}
    _PAGE_META_JS = (
        "(()=>{const t=document.body?document.body.innerText:'';"
        "const m=t.match(/发布时间：\\s*([0-9]{4}[-/年][0-9]{1,2}[-/月][0-9]{1,2}[^\\n]{0,10})/);"
        "return JSON.stringify({published_at:m?m[1]:'',title:document.title||''});})()"
    )

    def _browser_session(self) -> str:
        """browser 子命令用的 session 名（opencli v2 需要 --session <name>）。"""
        return self.session or "douyin-crawler"

    def fetch_page_meta(self, url: str) -> dict[str, str]:
        """打开视频页，一次拿齐「发布时间」与「页面标题」。

        抖音不返回 create_time 字段（数据在 XHR 里，SSR HTML 没有），
        页面 DOM 上有「发布时间：2026-10-15 15:29」文本（2026-11-05 实测）。

        走 DOM 兜底通道（opencli browser）→ 与已验证路径一致，
        且该通道带 CDP 端点路由 → 账号级隔离。

        Returns:
            {"published_at": "2026-10-15 15:29", "title": "..."}（可能为空串）
        """
        try:
            payload = self._dom.fetch_page_meta(url)
        except CdpDomError as exc:
            logger.info("douyin fetch_page_meta: DOM 通道失败 %s: %s", url[:60], exc)
            return {"published_at": "", "title": ""}
        return {
            "published_at": _normalize_douyin_date(payload.get("published_at", "")),
            "title": _clean_douyin_title(payload.get("title", "")),
        }

    def fetch_published_at(self, url: str) -> str:
        """仅取发布时间（兼容入口）。"""
        return self.fetch_page_meta(url).get("published_at", "")

    def note(self, url: str) -> dict[str, Any]:
        """视频详情。

        opencli 没有单视频详情命令，但 `user-videos` 返回完整字段（含 play_url
        直链、digg_count、duration）。这里用 user-videos 列表里匹配 aweme_id 的那条
        作为详情来源（单次命令拉列表后本地匹配，代价小）。

        契约对齐 notes.py：content 非空（标题+评论拼接），互动数结构化，
        image_list 为封面帧路径（由 download 阶段产出）。
        """
        aweme_id = self._extract_aweme_id(url)
        if not aweme_id:
            raise OpenCLIError(f"note: 无法从 URL 解析 aweme_id: {url}")
        self._assert_execution_active()
        cached = self._search_cache.get(url)
        # 优先用 user-videos 列表拿完整元数据（含 play_url 直链）；
        # 但它需要 sec_uid —— 未配置时不能硬依赖，否则整条详情链路失败。
        # 因此：sec_uid 可用才查列表，不可用则直接走缓存兜底。
        matched = None
        sec_uid = self._sec_uid_or_default()
        if sec_uid:
            try:
                payload = self.run([
                    "douyin", "user-videos", sec_uid,
                    # 评论接口在 opencli 里易 Detached 超时，默认关闭；评论文本非必需
                    "--limit", "20", "--with_comments", "false", "-f", "json",
                ])
            except OpenCLIError as exc:
                logger.info("douyin note: user-videos 查询失败，改用搜索缓存兜底: %s", exc)
                payload = []
            for row in self._rows(payload):
                if str(row.get("aweme_id")) == aweme_id:
                    matched = row
                    break
        if matched is None:
            # 列表里没有（搜索结果通常不在默认博主名下）→ 用搜索缓存元数据兜底
            cached = self._search_cache.get(url) or {}
            title = (cached.get("title") or "").strip()
            author = (cached.get("author") or "").strip()
            page_meta = self.fetch_page_meta(url)
            published_at = page_meta.get("published_at", "")
            # 无标题时用页面标题兜底（视频页 <title> 含文案）
            if not title:
                title = _clean_douyin_title(page_meta.get("title", ""))
            content = f"{title}\n{author}".strip()
            return {
                "title": title,
                "content": content or f"抖音视频 {aweme_id}",
                "like_count": cached.get("like_count"),
                "collect_count": None,
                "comment_count": cached.get("comment_count"),
                "share_count": cached.get("share_count"),
                # 抖音不返回 create_time → 从视频页抓发布时间（兜底分支同样需要）
                "published_at": published_at,
                "image_list": [],
                # 只取链接：抖音的公开访问地址即视频页链接（用户可点开观看）
                "play_url": url,
                "aweme_id": aweme_id,
                "type": "video",
                "_placeholder": True,
            }
        title = (matched.get("title") or matched.get("desc") or "").strip()
        comments = matched.get("top_comments") or []
        comment_text = " ".join(
            str(c.get("text") or c.get("content") or "") for c in comments if isinstance(c, dict)
        ).strip()
        content = f"{title}\n{comment_text}".strip()
        return {
            "title": title,
            "content": content or f"抖音视频 {aweme_id}",
            "like_count": matched.get("digg_count"),
            "collect_count": matched.get("collect_count"),
            "comment_count": matched.get("comment_count") or len(comments),
            "share_count": matched.get("share_count"),
            # 抖音不返回 create_time → 从视频页抓发布时间
            "published_at": matched.get("create_time", "") or self.fetch_page_meta(url).get("published_at", ""),
            "duration": matched.get("duration"),
            "play_url": matched.get("play_url", ""),
            "image_list": [],
            "aweme_id": aweme_id,
            "type": "video",
        }

    def blogger_notes(self, username: str, profile_url: str = "") -> list[dict[str, Any]]:
        """博主视频列表。profile_url 需含 sec_uid（/user/<sec_uid>）。

        这是抖音通道最稳定的入口（实测 search 被限流时 user-videos 仍正常）。
        """
        if not profile_url or not profile_url.strip():
            raise OpenCLIError("blogger_notes: profile_url 为空，跳过该博主")
        m = re.search(r"/user/(MS4wLjABAAAA[\w-]+)", profile_url)
        sec_uid = m.group(1) if m else ""
        if not sec_uid:
            # profile_url 非标准抖音主页 → 回退配置里的默认 sec_uid
            sec_uid = self._sec_uid_or_default()
        if not sec_uid:
            raise OpenCLIError(
                f"blogger_notes: 无法从 profile_url 提取 sec_uid，且未配置 douyin_sec_uid: {profile_url}"
            )
        self._assert_execution_active()
        target = getattr(self.settings, "xhs_search_target_count", 50)
        limit = min(target, 20)  # opencli 上限 20
        results: list[dict[str, Any]] = []
        try:
            rows = self.run([
                "douyin", "user-videos", sec_uid,
                "--limit", str(limit), "--with_comments", "false", "-f", "json",
            ])
            for row in self._rows(rows):
                url = row.get("url") or (f"https://www.douyin.com/video/{row.get('aweme_id')}" if row.get("aweme_id") else "")
                if not url:
                    continue
                results.append({
                    "title": (row.get("desc") or row.get("title") or "博主视频").strip(),
                    "url": url,
                    "author": username,
                })
        except Exception as exc:  # noqa: BLE001 - 快通道失败统一落 DOM 回退
            self._warn(f"user-videos 快通道失败（{exc}），回退 DOM 通道")
        if not results:
            # 2026-11-27：快通道（opencli douyin user-videos）实测 EMPTY_RESULT
            # （接口限流/失效），但 DOM 通道同账号能拿到真实视频列表。
            # 空结果时回退 DOM（带拟人化滚动 + 全局节拍，见 douyin_dom_channel._eval）。
            self._warn("user-videos 快通道无数据，回退 DOM 通道抓取博主主页")
            dom_profile = f"https://www.douyin.com/user/{sec_uid}"
            for item in self._dom.fetch_video_links(dom_profile, limit=limit):
                results.append({
                    "title": (item.get("title") or "博主视频").strip(),
                    "url": item.get("url") or "",
                    "author": username,
                })
        return results

    # ── 下载 ─────────────────────────────────────────────────────

    # 2026-11-05 决策：抖音不做 OCR、不下载媒体，只取链接。
    # 声明给流水线：跳过媒体下载阶段（避免 0 图告警与重试）。
    supports_media_download = False
    # 来源平台标识（写入 notes.platform）
    platform = "douyin"

    def download(self, url: str, output_dir: Path, *, settle_timeout: float = 30.0) -> list[Path]:
        """抖音不做媒体下载 —— 只取链接，返回空列表。

        2026-11-05 决策：抖音视频不抽帧、不做 OCR，活动信息以「标题 + 正文 +
        视频直链」形式产出。因此这里直接返回空列表：
        - 省掉 74MB 视频下载 + ffmpeg 抽帧（实测耗时与带宽主要在这）
        - 流水线 notes.download_note 会因 images 为空打 0 图告警 →
          由 supports_media_download 标记让上游跳过该分支

        视频直链记录在 note() 返回的 play_url 字段（随 raw_data 落库）。
        """
        logger.debug("douyin download: 跳过媒体下载（只取链接）url=%s", url)
        return []


def _normalize_douyin_date(text: str) -> str:
    """把抖音页面时间文本归一化为 "YYYY-MM-DD HH:MM"。

    支持 "2026-10-15 15:29" / "2026-10-15" / "2026年10月15日 15:29" 等。
    解析失败原样返回（由下游 published_at.extract_published_at 兜底）。
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    m = re.search(
        r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?"
        r"(?:\s*(\d{1,2}):(\d{2}))?",
        raw,
    )
    if not m:
        return raw
    year, month, day, hour, minute = m.groups()
    try:
        return (
            f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
            + (f" {int(hour):02d}:{minute}" if hour else "")
        )
    except (TypeError, ValueError):
        return raw


def _parse_page_meta(raw: Any) -> dict[str, str]:
    """解析 fetch_page_meta 的 eval 返回值 → {"published_at","title"}。"""
    text = ""
    if isinstance(raw, dict):
        text = str(raw.get("data") or "")
    elif isinstance(raw, str):
        text = raw
    text = text.strip()
    if not text:
        return {"published_at": "", "title": ""}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {"published_at": "", "title": ""}
    if not isinstance(data, dict):
        return {"published_at": "", "title": ""}
    return {
        "published_at": _normalize_douyin_date(str(data.get("published_at") or "")),
        "title": _clean_douyin_title(str(data.get("title") or "")),
    }


def _clean_douyin_title(title: str) -> str:
    """抖音页面标题形如 "宁波也有越南咖啡啦！ - 抖音" → 去掉后缀。"""
    return re.sub(r"\s*[-_|]\s*抖音\s*$", "", (title or "").strip()).strip()
