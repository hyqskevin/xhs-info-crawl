"""API 优先的 XhsApiAdapter：与 OpenCLIAdapter 鸭子类型兼容的适配器。

关联改造: 2026-11-05 xhs-info-crawl API-first 改造（任务 3）

契约对齐（crawl_task.py / crawl/search.py / crawl/notes.py 消费侧）：
- 构造: (settings, session=..., cdp_endpoint=..., profile_alias=...)
- bind_task(task_id, run_token, execution_guard=..., warning_sink=...)
- check_login() -> {"logged_in": bool, "user_id": ..., ...}（可抛 AuthenticationRequired）
- search_recent(query, recent_filter) -> [{"title","url","published_text"}]
- note(url) -> {"title","content","like_count",...}（notes.py download_note 消费）
- blogger_notes(username, profile_url) -> [{"title","url","author"}]
- download(url, output_dir) -> list[Path]
- close_session() / logout() -> bool
- fetch_my_user_id() -> str | None

降级语义：
- 无凭据/导不出 → 直接抛 AuthenticationRequired（组合适配器不把它当 API 失败，
  直接走 OpenCLI）
- API 401/461/-100 → 清凭据 + 抛 AuthenticationRequired（同上）
- 其余 API 错误 → 抛 XhsApiError(OpenCLIError 子类)，组合适配器回退 OpenCLI

排序/筛选映射：
- search_recent 的 recent_filter（'一周内'/'一天内'/'不限'）→ API 排序参数。
  内部接口没有精确的时间窗参数，用 time_descending 排序 + 客户端按 published_text
  过滤近似实现（DOM 版是点 UI 筛选，同样非精确）。
"""
from __future__ import annotations

import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse, parse_qs

from app.services import api_credentials
from app.services.api_credentials import CredentialsMissing
from app.services.crawler import AuthenticationRequired, OpenCLIError
from app.services.global_request_pacer import get_pacer
from app.services.xhs_api_client import (
    SORT_TIME_DESC,
    XhsApiClient,
    XhsApiError,
    XhsAuthExpired,
    _parse_xsec_note_id,
)

logger = logging.getLogger(__name__)

_CST = timezone(timedelta(hours=8))


class XhsApiAdapter:
    """API 通道适配器。签名库/凭据缺失时构造成功但调用时抛错（供回退）。"""

    def __init__(
        self,
        settings,
        session: str = "xhs-crawler",
        cdp_endpoint: str | None = None,
        profile_alias: str | None = None,
    ) -> None:
        self.settings = settings
        self.session = session
        self.cdp_endpoint = cdp_endpoint
        # profile_alias 仅作兼容占位；API 通道不需要它
        self.profile_alias = profile_alias
        self._current_task_id: int | None = None
        self._current_run_token: str | None = None
        self._execution_guard: Callable[[], None] | None = None
        self._warning_sink: Callable[[str], None] | None = None
        self._client: XhsApiClient | None = None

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

    def _get_client(self) -> XhsApiClient:
        if self._client is not None:
            return self._client
        creds = api_credentials.ensure_credentials(self.settings, self.session, self.cdp_endpoint)
        if not creds.get("cookies"):
            raise CredentialsMissing(f"账号 {self.session!r} 无 cookie 凭据")
        self._client = XhsApiClient(
            cookies=creds["cookies"],
            user_agent=creds.get("user_agent") or "",
            # 2026-11-19：账号标识传给客户端，供全局节拍器做退避维度
            account_key=self.session,
        )
        return self._client

    def _invalidate_client(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        try:
            api_credentials.clear_credentials(self.settings, self.session)
        except OSError:
            pass

    def close_session(self) -> bool:
        self._invalidate_client()
        return True

    def logout(self) -> bool:
        # API 通道无法主动登出平台侧；只清本地凭据
        self._invalidate_client()
        return True

    # ── 登录态 ───────────────────────────────────────────────────

    def check_login(self, foreground: bool = False, timeout: int | None = None) -> dict[str, Any]:
        """API 侧登录预检：ping selfinfo。

        - 凭据缺失 → CredentialsMissing（组合适配器视作「API 不可用」，非「未登录」）
        - 凭据在但服务端判未登录 → AuthenticationRequired（触发回退 OpenCLI）
        """
        try:
            client = self._get_client()
        except CredentialsMissing as exc:
            return {"logged_in": False, "reason": "no_api_credentials", "detail": str(exc)}
        try:
            ok = client.ping()
        except XhsAuthExpired as exc:
            self._invalidate_client()
            raise AuthenticationRequired(f"API 登录态失效: {exc}") from exc
        except XhsApiError as exc:
            raise AuthenticationRequired(f"API ping 失败: {exc}") from exc
        return {"logged_in": bool(ok), "reason": "api_ping", "channel": "api"}

    def fetch_my_user_id(self) -> str | None:
        try:
            client = self._get_client()
            data = client._request("GET", "/api/sns/web/v2/user/me")
        except (CredentialsMissing, XhsApiError, XhsAuthExpired):
            return None
        uid = (data or {}).get("user_id") or ""
        return str(uid) if uid else None

    # ── 搜索 ─────────────────────────────────────────────────────

    def search_recent(self, query: str, recent_filter: str = "一周内") -> list[dict[str, Any]]:
        if not query or not query.strip():
            raise XhsApiError(f"search_recent: 查询关键词为空（query={query!r}）")
        self._assert_execution_active()
        client = self._get_client()
        try:
            items = client.search_notes(keyword=query.strip(), sort=SORT_TIME_DESC)
        except XhsAuthExpired:
            self._invalidate_client()
            raise AuthenticationRequired("API 登录态失效（搜索），请走 OpenCLI 通道重新登录") from None
        target = getattr(self.settings, "xhs_search_target_count", 50)
        results: list[dict[str, Any]] = []
        for item in items:
            row = XhsApiClient.search_item_to_adapter(item)
            if row is None:
                continue
            results.append(row)
            if len(results) >= target:
                break
        # 时间窗近似过滤：非「不限」时按 published_text 粗筛
        if recent_filter not in ("", "不限"):
            results = [r for r in results if _within_recent_window(r.get("published_text", ""), recent_filter)]
        return results

    # ── 详情 ─────────────────────────────────────────────────────

    def note(self, url: str) -> dict[str, Any]:
        if not url or not url.strip():
            raise XhsApiError("note: 笔记 url 为空，无法抓取详情")
        parsed = _parse_xsec_note_id(url)
        if parsed is None:
            raise XhsApiError(f"note: 无法从 URL 解析 note_id/xsec_token: {url}")
        note_id, token, source = parsed
        if not token:
            # 无 token 的 URL 让 opencli 兜底处理（API 侧 feed 必须带 token）
            raise XhsApiError(f"note: URL 缺少 xsec_token（API 通道必需）: {url}")
        self._assert_execution_active()
        client = self._get_client()
        try:
            card = client.get_note_detail(note_id, token, source)
        except XhsAuthExpired:
            self._invalidate_client()
            raise AuthenticationRequired("API 登录态失效（详情），请走 OpenCLI 通道") from None
        if not card:
            raise XhsApiError(f"note: feed 返回空 note_card note_id={note_id}")
        return XhsApiClient.note_card_to_detail(card)

    # ── 博主笔记 ─────────────────────────────────────────────────

    def blogger_notes(self, username: str, profile_url: str = "") -> list[dict[str, Any]]:
        if not profile_url or not profile_url.strip():
            raise XhsApiError("blogger_notes: profile_url 为空，跳过该博主")
        m = re.search(r"/user/profile/([^/?]+)", profile_url)
        if not m:
            raise XhsApiError(f"blogger_notes: 无法从 profile_url 提取 user-id: {profile_url}")
        user_id = m.group(1)
        self._assert_execution_active()
        client = self._get_client()
        try:
            items = client.get_user_posted(user_id)
        except XhsAuthExpired:
            self._invalidate_client()
            raise AuthenticationRequired("API 登录态失效（博主笔记），请走 OpenCLI 通道") from None
        target = getattr(self.settings, "xhs_search_target_count", 50)
        results: list[dict[str, Any]] = []
        for item in items:
            row = XhsApiClient.posted_item_to_adapter(item, username)
            if row is not None:
                results.append(row)
            if len(results) >= target:
                break
        return results

    # ── 图片下载 ─────────────────────────────────────────────────

    def download(self, url: str, output_dir: Path, *, settle_timeout: float = 30.0) -> list[Path]:
        """从详情接口拿 image_list 直链后 httpx 下载。

        ⚠️ 不复用 self.note()：note() 失败会连带让 download 失败两次
        （2026-11-05 回归发现：API 通道 download 内部调 note，note 抛错后
        组合适配器回退 opencli，note 被重复调用）。这里直接调 feed 接口取图片。
        """
        import httpx

        if not url or not url.strip():
            raise XhsApiError("download: 笔记 url 为空")
        parsed = _parse_xsec_note_id(url)
        if parsed is None:
            raise XhsApiError(f"download: 无法从 URL 解析 note_id/xsec_token: {url}")
        note_id, token, source = parsed
        if not token:
            raise XhsApiError(f"download: URL 缺少 xsec_token（API 通道必需）: {url}")
        client = self._get_client()
        try:
            card = client.get_note_detail(note_id, token, source)
        except XhsAuthExpired:
            self._invalidate_client()
            raise AuthenticationRequired("API 登录态失效（图片下载），请走 OpenCLI 通道") from None
        image_urls = [
            (img.get("url_default") or img.get("url") or "")
            for img in (card.get("image_list") or [])
        ]
        image_urls = [u for u in image_urls if u]
        if not image_urls:
            raise XhsApiError(f"download: 详情无 image_list url={url}")
        output_dir.mkdir(parents=True, exist_ok=True)
        # 下载时用与详情一致的 UA（防盗链对 UA 通常不敏感，但保持一致更稳）
        ua = self._client._ua if self._client else ""
        headers = {"User-Agent": ua, "Referer": "https://www.xiaohongshu.com/"}
        # 2026-11-10：图片请求节流。
        # 背景：原先一篇笔记的 N 张图是**连续瞬间**发出（N 次 httpx 请求），
        # 一篇 20 图的笔记 = 20 连击，对账号/IP 的请求画像极不友好。
        # 现在每张图之间插入「基础间隔 + 随机抖动」，把连击摊平。
        img_interval = float(getattr(self.settings, "note_image_interval_seconds", 0.0) or 0.0)
        img_jitter = float(getattr(self.settings, "note_image_interval_jitter_seconds", 0.0) or 0.0)
        saved: list[Path] = []
        fetched = 0
        for i, img_url in enumerate(image_urls, start=1):
            suffix = ".jpg"
            m = re.search(r"\.(jpg|jpeg|png|webp)(?:\?|$)", img_url)
            if m:
                suffix = f".{m.group(1)}"
            dest = output_dir / f"{i:03d}{suffix}"
            if dest.exists():
                saved.append(dest)
                continue
            # 节流：不是第一张实际下载的图片 → 先等间隔
            if fetched > 0 and img_interval > 0:
                delay = img_interval + (random.uniform(0, img_jitter) if img_jitter > 0 else 0.0)
                self._assert_execution_active()
                time.sleep(delay)
            for attempt in range(2):
                try:
                    # 2026-11-26（红线 #2 修复）：图片 CDN 下载并入全局节拍线。
                    # 此前图间 0.8s+抖动是「图与图」的本地间隔，但**不与 API 请求共享
                    # 速率线** —— 下载图片时会在 API 请求的间隔内插发，从服务端看
                    # 总速率翻倍。改为每张图前过 pacer，与搜索/详情/其它出站共享
                    # 同一条速率线。原有 img_interval 保留作为图间的额外缓冲。
                    get_pacer().acquire(self.session)
                    with httpx.stream("GET", img_url, headers=headers, timeout=30.0, follow_redirects=True) as resp:
                        resp.raise_for_status()
                        with dest.open("wb") as f:
                            for chunk in resp.iter_bytes():
                                f.write(chunk)
                    saved.append(dest)
                    fetched += 1
                    break
                except (httpx.HTTPError, OSError) as exc:
                    if attempt == 1:
                        self._warn(f"图片下载失败（跳过）: {img_url[:80]}...: {exc}")
                    else:
                        time.sleep(1.0)
        return saved


def _within_recent_window(published_text: str, recent_filter: str) -> bool:
    """粗筛 published_text 是否落在时间窗内。解析失败一律放行（宁多勿漏）。"""
    text = (published_text or "").strip()
    if not text:
        return True
    now = datetime.now(_CST)
    window_days = 1 if recent_filter in ("一天内", "当天") else 7 if "周" in recent_filter else 30 if "月" in recent_filter else None
    if window_days is None:
        return True
    try:
        dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=_CST)
    except ValueError:
        return True
    return dt >= now - timedelta(days=window_days + 1)
