"""小红书 Web 内部接口签名客户端（xhshow 纯算法签名）。

关联改造: 2026-11-05 xhs-info-crawl API-first 改造（任务 3）

原理（对齐 MediaCrawler 源码核读结论，不引入其非商用代码）：
- 端点为小红书 web 前端自用的内部接口（edith.xiaohongshu.com），
  非开放平台 API；凭有效登录 cookie + 正确签名即可调用。
- 签名依赖 MIT 协议的 xhshow 库（https://github.com/Cloxl/xhshow），
  生成 X-S / X-T / x-S-Common / X-B3-Traceid 四个头。
- xhshow 的签名入参需要 cookie 中的 a1；凭据由 api_credentials 导出。

与 MediaCrawler 的差异：
- 仅实现本项目需要的 4 个端点（搜索/详情/博主笔记/自检），
  不含评论、词云、媒体聚合下载等。
- 错误语义对齐本项目 crawler.py：AuthenticationRequired / CrawlHalted / OpenCLIError。
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from typing import Any
from urllib.parse import quote

import httpx

from app.services.api_credentials import cookie_header
from app.services.crawler import AuthenticationRequired, OpenCLIError
from app.services.global_request_pacer import get_pacer

logger = logging.getLogger(__name__)

XHS_HOST = "https://edith.xiaohongshu.com"
WEB_HOST = "https://www.xiaohongshu.com"

# 搜索排序（对齐 MediaCrawler field.py 枚举值，值为小红书前端实际取值）
SORT_GENERAL = "general"
SORT_POPULARITY = "popularity_descending"
SORT_TIME_DESC = "time_descending"

_UA_TEMPLATES = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{v}.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{v}.0.0.0 Safari/537.36",
)


def _default_ua() -> str:
    return _UA_TEMPLATES[0].format(v=random.randint(130, 156))


class XhsApiError(OpenCLIError):
    """API 客户端错误（网络/签名/响应结构）。继承 OpenCLIError 以复用既有异常处理。"""


class XhsAuthExpired(AuthenticationRequired):
    """API 判定登录态失效（401/461）。组合适配器据此清凭据并回退 OpenCLI。"""


class XhsAccountRateLimited(XhsApiError):
    """账号被小红书限权/降权（业务码 -104「您当前登录的账号没有权限访问」）。

    2026-11-09 新增。**不是登录态问题**，重新导出凭据无用 —— 需要降低请求频率
    并冷却。实测表现：账号A 连续高频请求被降权，同一时刻账号B 完全正常。
    """


def _parse_xsec_note_id(url: str) -> tuple[str, str, str] | None:
    """从小红书 URL 提取 (note_id, xsec_token, xsec_source)。"""
    m = re.search(r"/(?:explore|search_result|discovery/item)/([0-9a-f]{24})\?[^ ]*xsec_token=([^&]+)", url or "")
    if not m:
        m = re.search(r"/(?:explore|search_result|discovery/item)/([0-9a-f]{24})", url or "")
        if not m:
            return None
        return m.group(1), "", "pc_search"
    token = m.group(2)
    source = "pc_search"
    if "xsec_source=" in (url or ""):
        sm = re.search(r"xsec_source=([^&]+)", url)
        if sm:
            source = sm.group(1)
    return m.group(1), token, source


class XhsApiClient:
    """轻量小红书内部接口客户端（同步 httpx，与 Celery worker 模型一致）。

    2026-11-19 拟人化加固（P0）：
    - **UA 一致性**：签名指纹（x-s-common 生成链）用的 UA 与 HTTP 头 UA 必须是
      同一个字符串 —— 即凭据导出时账号浏览器的真实 UA。此前 HTTP 头用真实 UA、
      xhshow 内部指纹用写死的 Windows Edge UA，服务端交叉比对即穿帮。
    - **有状态签名**：每个账号持有一个 xhshow SessionManager（sequence /
      page_load_timestamp 随请求演化），签名呈现「同一浏览会话连续操作」的
      状态连续性，而非每次冷启动新页面。
    """

    def __init__(
        self,
        cookies: list[dict],
        user_agent: str = "",
        timeout: float = 15.0,
        account_key: str = "default",
    ) -> None:
        self._cookie_header = cookie_header(cookies)
        m = re.search(r"a1=([^;]+)", self._cookie_header)
        self._a1 = m.group(1) if m else ""
        self._ua = user_agent or _default_ua()
        self._timeout = timeout
        # 账号标识：节拍器按账号维度做退避放大（被风控账号自动放慢）
        self._account = account_key
        # 签名器：单例 + 注入与 HTTP 头一致的 UA（P0 修复核心）
        self._signer = self._build_signer()
        # 会话状态：签名内部 sequence/window_props 随请求演化（P0 修复核心）
        self._session_lock = threading.Lock()
        self._sign_session = self._build_sign_session()
        self._client = httpx.Client(
            base_url=XHS_HOST,
            timeout=timeout,
            # HTTP/2：与真实浏览器一致（xhshow 签名场景浏览器同域走 h2）。
            # 依赖 h2 包；未安装时 httpx 自动回退 HTTP/1.1。
            http2=True,
            headers={
                "User-Agent": self._ua,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Origin": WEB_HOST,
                "Referer": f"{WEB_HOST}/",
                "Cookie": self._cookie_header,
                # Chrome fetch 元数据头组（edith API 走跨域 fetch，与浏览器一致）
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-site",
                # Accept-Encoding 由 httpx 自动带：安装 brotli/zstandard 后
                # 自动包含 gzip/deflate/br/zstd，与 Chrome 一致
            },
        )

    # ── 签名器构造 ────────────────────────────────────────────────

    def _build_signer(self):
        """构造与请求 UA 一致的 xhshow 签名器；xhshow 缺失时返回 None。"""
        try:
            from xhshow import Xhshow
            from xhshow.config import CryptoConfig
        except ImportError:
            return None
        # 关键：PUBLIC_USERAGENT 是 x-s-common 指纹生成链的 UA 来源
        # （fingerprint.generate(user_agent=config.PUBLIC_USERAGENT) → fp["x1"]）。
        # 必须与 HTTP 头 User-Agent 逐字节一致，否则服务端头/指纹交叉校验穿帮。
        cfg = CryptoConfig().with_overrides(PUBLIC_USERAGENT=self._ua)
        return Xhshow(cfg)

    def _build_sign_session(self):
        """构造签名会话状态管理器；xhshow 缺失时返回 None（退化为无状态签名）。

        复用 signer 的 config，保证 session 随机范围与签名器一致。
        """
        try:
            from xhshow.session import SessionManager
        except ImportError:
            return None
        cfg = self._signer.config if self._signer is not None else None
        return SessionManager(cfg)

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass

    def _account_key(self) -> str:
        """账号标识（供节拍器做退避维度）。"""
        return getattr(self, "_account", "default")

    # ── 签名与请求 ────────────────────────────────────────────────

    def _sign_headers(self, uri: str, data: dict | None, method: str) -> dict[str, str]:
        # 2026-11-19（P0）：改为实例级签名器 + 会话状态。
        # - self._signer：构造时注入与 HTTP 头一致的 UA（CryptoConfig.PUBLIC_USERAGENT）
        # - self._sign_session：SessionManager 让 X-S 内部 sequence/page_load
        #   状态随请求演化（模拟同一浏览会话），签名不再每次冷启动。
        #   SessionManager 非线程安全 → 调用侧已由节拍器串行化，这里仍加锁兜底。
        # - xhshow 缺失时保持旧报错语义（延迟到真正签名才报，构造不炸）。
        if self._signer is None:
            try:
                from xhshow import Xhshow  # noqa: F401
            except ImportError as exc:
                raise XhsApiError(
                    "缺少 xhshow 依赖（小红书 API 签名需要），请 uv add xhshow"
                ) from exc
            # 理论不可达：_signer 只在 ImportError 时为 None
            raise XhsApiError("签名器初始化失败（xhshow 构造异常）")
        payload = data or {}
        with self._session_lock:
            if method.upper() == "POST":
                h = self._signer.sign_headers_post(
                    uri=uri, cookies=self._cookie_header, payload=payload,
                    session=self._sign_session,
                )
            else:
                h = self._signer.sign_headers_get(
                    uri=uri, cookies=self._cookie_header, params=payload,
                    session=self._sign_session,
                )
        return {
            "X-S": h.get("x-s", ""),
            "X-T": h.get("x-t", ""),
            "x-S-Common": h.get("x-s-common", ""),
            "X-B3-Traceid": h.get("x-b3-traceid", ""),
        }

    @staticmethod
    def _build_query_string(params: dict) -> str:
        """query 编码对齐浏览器行为（逗号不转义），保证与签名串一致。

        httpx 默认 params 编码会把逗号转义为 %2C，与签名时用的串不一致 → 406。
        实测（2026-11-05 account-1）：image_formats=jpg,webp,avif 场景复现并验证此修复。
        """
        parts = []
        for key, value in params.items():
            value_str = str(value) if value is not None else ""
            parts.append(f"{key}={quote(value_str, safe=',')}")
        return "&".join(parts)

    def _request(self, method: str, uri: str, data: dict | None = None) -> dict:
        headers = self._sign_headers(uri, data, method)
        # 2026-11-19：全局出站节拍器。所有 API 通道请求在此排队，
        # 与 DOM 通道（opencli）共享同一条速率线。
        # 起因：11-17 任务 74 被风控 —— 博主遍历路径（user_posted）
        # 5 秒内连发 18 个请求，间隔 0~1 秒。
        get_pacer().acquire(self._account_key())
        try:
            if method.upper() == "POST":
                resp = self._client.post(uri, json=data, headers=headers)
            elif data:
                # 手工拼 query：编码与签名串一致（逗号不转义）
                resp = self._client.get(f"{uri}?{self._build_query_string(data)}", headers=headers)
            else:
                resp = self._client.get(uri, headers=headers)
        except httpx.HTTPError as exc:
            raise XhsApiError(f"小红书 API 网络错误: {exc}") from exc
        if resp.status_code in (401, 403):
            raise XhsAuthExpired(f"小红书 API 返回 {resp.status_code}，登录态失效")
        if resp.status_code == 461:
            # ⚠️ 461 语义需按 body 区分（2026-11-06 / 2026-11-10 实测）：
            #   - code=300031「当前笔记暂时无法浏览」→ 单篇问题（下架/权限），**不是**登录态失效
            #     → 抛普通 XhsApiError，让上层当作该篇失败、其余继续
            #   - code=0 → 小红书主动拦截但业务层没给错误码（HTTP 层 461）。
            #     2026-11-10 实测：搜索接口命中风控时就是这个形态 —— 同账号
            #     ping(selfinfo) 正常、搜索返回 461/code=0，页面端则被重定向到
            #     /website-login/captcha（verifyBiz=461 滑块拼图）。
            #     语义上是**账号级风控**，不是登录态失效：
            #     ① 重新导出凭据无用（cookie 是好的）；
            #     ② 切到 DOM 通道绕不过（DOM 与 API 同一账号同一 cookie）；
            #     ③ 唯一有效手段是换账号或冷却。
            #     → 抛 XhsAccountRateLimited，走上层 failover 换账号链。
            #   - 其它 code（如 -100/-101）→ 才是登录态问题 → XhsAuthExpired（清凭据 + 回退 DOM）
            detail = ""
            body_code: object = None
            try:
                body461 = resp.json()
                body_code = body461.get("code")
                detail = f"code={body_code} msg={body461.get('msg')}"
            except (json.JSONDecodeError, ValueError):
                detail = resp.text[:120]
            if "300031" in detail or "无法浏览" in detail:
                raise XhsApiError(f"小红书 API 461：笔记暂时无法浏览（{detail}）")
            if body_code in (0, "0"):
                raise XhsAccountRateLimited(
                    f"小红书 API 返回 461（{detail}）：账号级风控拦截，"
                    "需切换账号或冷却后重试（重新导出凭据无效）"
                )
            raise XhsAuthExpired(f"小红书 API 返回 461，登录态失效（{detail}）")
        if resp.status_code == 464:
            raise XhsApiError("小红书 API 返回 464（签名/风控校验失败），xhshow 版本可能过期")
        if resp.status_code == 406:
            raise XhsApiError("小红书 API 返回 406（GET 签名与 query 编码不一致）")
        resp.raise_for_status()
        try:
            body = resp.json()
        except json.JSONDecodeError as exc:
            raise XhsApiError(f"小红书 API 返回非 JSON（status={resp.status_code}）") from exc
        if not isinstance(body, dict):
            raise XhsApiError("小红书 API 返回结构异常（非 dict）")
        code = body.get("code")
        # 登录态失效的业务码：-100（未登录）/ -101（无登录信息，或登录信息为空）
        # 2026-11-06 实测：账号 Chrome 实例重启后缓存 cookie 失效 → 返回 -101
        #   （原先只认 -100 → 被当普通业务错误 → 不清凭据、不重新导出 → 永久失败）
        if code in (-100, -101):
            raise XhsAuthExpired(f"小红书 API 返回 code={code}（未登录/登录信息失效）")
        # 2026-11-09 新增：-104 = 账号被限权/降权（不是登录态问题）
        #   实测：连续高频请求后账号侧返回「您当前登录的账号没有权限访问」，
        #   账号1 同时正常 → 说明是账号级风控而非登录失效。
        #   语义上属于「需要退避冷却」，与 XhsAuthExpired（重新导出凭据）不同。
        if code == -104:
            raise XhsAccountRateLimited(
                f"小红书 API 返回 code=-104（账号被限权：{body.get('msg')}）；"
                "需降低请求频率并冷却后重试"
            )
        if code not in (None, 0, "0", "success"):
            raise XhsApiError(f"小红书 API 业务错误 code={code} msg={body.get('msg')}")
        return body.get("data", body)

    # ── 端点封装 ─────────────────────────────────────────────────

    def ping(self) -> bool:
        """登录态自检：v2/user/me 返回 user_id 即有效；guest=true 为访客态。"""
        data = self._request("GET", "/api/sns/web/v2/user/me") or {}
        if data.get("user_id"):
            return True
        return not bool(data.get("guest"))

    def search_notes(
        self,
        keyword: str,
        page: int = 1,
        page_size: int = 20,
        sort: str = SORT_TIME_DESC,
        note_type: int = 0,
    ) -> list[dict[str, Any]]:
        """关键词搜索。返回 items 列表（含 note_id / xsec_token / note_card）。"""
        uri = "/api/sns/web/v1/search/notes"
        # search_id 用 xhshow 原生生成器（base36 ~21 字符，对齐前端真实格式），
        # 不再用「毫秒时间戳+3位随机数」拼接（格式指纹可被服务端识别）
        if self._signer is not None:
            search_id = self._signer.get_search_id()
        else:
            search_id = f"{int(time.time() * 1000)}{random.randint(100, 999)}"
        data = {
            "keyword": keyword,
            "page": page,
            "page_size": page_size,
            "search_id": search_id,
            "sort": sort,
            "note_type": note_type,
        }
        body = self._request("POST", uri, data)
        return ((body or {}).get("items")) or []

    def get_note_detail(self, note_id: str, xsec_token: str, xsec_source: str = "pc_search") -> dict[str, Any]:
        """笔记详情（feed 接口）。返回 note_card dict。"""
        uri = "/api/sns/web/v1/feed"
        data = {
            "source_note_id": note_id,
            "image_formats": ["jpg", "webp", "avif"],
            "extra": {"need_body_topic": 1},
            "xsec_source": xsec_source,
            "xsec_token": xsec_token,
        }
        body = self._request("POST", uri, data)
        items = (body or {}).get("items") or []
        if not items:
            return {}
        return items[0].get("note_card") or {}

    def get_user_posted(self, user_id: str, cursor: str = "", num: int = 30) -> list[dict[str, Any]]:
        """博主主页笔记列表（含每条的 xsec_token）。返回 notes 列表。

        xsec_token/xsec_source 为网关要求的固定参数（空 token + pc_feed 可用，
        实测 2026-11-05；缺参会 406）。
        """
        uri = "/api/sns/web/v1/user_posted"
        params: dict[str, Any] = {
            "num": num,
            "cursor": cursor,
            "user_id": user_id,
            "image_formats": "jpg,webp,avif",
            "xsec_token": "",
            "xsec_source": "pc_feed",
        }
        body = self._request("GET", uri, params)
        return ((body or {}).get("notes")) or []

    # ── 结构转换（对齐 OpenCLIAdapter 的返回契约） ────────────────

    @staticmethod
    def search_item_to_adapter(item: dict) -> dict[str, Any] | None:
        """search/notes 的 item → OpenCLIAdapter.search_recent 的条目契约。

        契约（见 crawl/search.py 消费侧）：{title, url, published_text}
        url 必须带 xsec_token（notes.py download_note 依赖）。
        """
        note_card = item.get("note_card") or {}
        note_id = item.get("id") or note_card.get("note_id") or ""
        token = item.get("xsec_token") or ""
        if not note_id:
            return None
        title = (note_card.get("display_title") or note_card.get("title") or "").strip()
        url = f"{WEB_HOST}/explore/{note_id}?xsec_token={quote(token)}&xsec_source=pc_search"
        # 时间戳（ms）→ 相对文本，供 published_at.extract_published_at 兜底解析
        ts = note_card.get("time")
        published_text = ""
        if isinstance(ts, (int, float)) and ts > 0:
            published_text = time.strftime("%Y-%m-%d", time.localtime(ts / 1000))
        return {"title": title, "url": url, "published_text": published_text}

    @staticmethod
    def note_card_to_detail(card: dict) -> dict[str, Any]:
        """feed 的 note_card → OpenCLIAdapter.note() 的 detail 契约。

        契约（notes.py download_note 消费侧）：
        - content: 正文（desc）
        - title: 标题
        - like_count / collect_count / comment_count: int（_extract_engagement 候选名）
        - published_at: "YYYY-MM-DD HH:MM" 文本（extract_published_at 绝对日期路径）
        - image_list: 图片 URL 列表（download 用）
        - raw note_card 全量保留（raw_data 字段落库）
        """
        interact = card.get("interact_info") or {}
        img_list = card.get("image_list") or []
        ts = card.get("time")
        published = ""
        if isinstance(ts, (int, float)) and ts > 0:
            published = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts / 1000))

        def _int(v: Any) -> int:
            try:
                # interact_info 的值可能是 "1.2万" 这类文本；这里保守转 int，失败 0
                s = str(v or "0")
                if s.endswith("万"):
                    return int(float(s[:-1]) * 10000)
                return int(float(s))
            except (TypeError, ValueError):
                return 0

        image_urls = []
        for img in img_list:
            u = img.get("url_default") or img.get("url") or ""
            if u:
                image_urls.append(u)
        return {
            "title": card.get("title") or card.get("desc", ""),
            "content": card.get("desc", ""),
            "like_count": _int(interact.get("liked_count")),
            "collect_count": _int(interact.get("collected_count")),
            "comment_count": _int(interact.get("comment_count")),
            "share_count": _int(interact.get("share_count")),
            "published_at": published,
            "time": ts,
            "image_list": image_urls,
            "type": card.get("type", ""),
            "note_url": f"{WEB_HOST}/explore/{card.get('note_id', '')}",
            "_raw": card,
        }

    @staticmethod
    def posted_item_to_adapter(item: dict, username: str) -> dict[str, Any] | None:
        """user_posted 的 item → blogger_notes 条目契约 {title, url, author}。"""
        note_id = item.get("note_id") or ""
        token = item.get("xsec_token") or ""
        if not note_id or not token:
            return None
        card = item if "display_title" in item else (item.get("note_card") or item)
        title = (card.get("display_title") or card.get("title") or "博主笔记").strip()
        url = f"{WEB_HOST}/explore/{note_id}?xsec_token={quote(token)}&xsec_source=pc_search"
        return {"title": title, "url": url, "author": username}
