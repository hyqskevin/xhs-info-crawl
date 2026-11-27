"""抖音 DOM 通道（说明与能力边界）。

关联改造: 2026-11-06 抖音双通道评估（任务 12）

## 结论：抖音无法做真正的双通道并行

实测证据（2026-11-06）：
1. 抖音快通道（opencli douyin search）本身就是 opencli 子进程。
2. 并发跑第二个 opencli 会撞 npm symlink 竞态：
   "Could not create symlink at ~/.opencli/node_modules/@jackwener/opencli: EEXIST"
   （两个 opencli 同时启动时其中一个直接失败）。
3. 尝试用 CDP 直连绕开子进程，两种方式都不通：
   - ❌ browser 级 websocket + Target.attachToTarget(flatten) → 命令无响应（卡死）
   - ❌ page 级 websocket（PUT /json/new → /devtools/page/<id>）→ Page.enable 即超时
     （ChromePool 实例的页面被 opencli 扩展接管，不响应裸 CDP 命令）
4. ✅ **opencli browser 命令在 ChromePool 实例上完全可用**：
   OPENCLI_CDP_ENDPOINT=http://127.0.0.1:9223 opencli browser --session X open <url>
   → eval 能拿到「发布时间：2026-10-15 15:29」（实测）。

因此抖音采用**串行双路径**（非并发）：
- 快路径：opencli douyin search / user-videos（拿标题+点赞+链接）
- 兜底路径：opencli browser + eval（拿发布时间等页面独有信息）
两条都是 opencli 子进程，串行执行天然无竞态。

小红书则不同：API 通道是纯 httpx，不启子进程，与 DOM 通道（opencli）无冲突，
**可以真并发**（见 composite_adapter.py）。
"""
from __future__ import annotations

import json
import logging
import random
import time
from typing import Any

import httpx

from app.services.global_request_pacer import get_pacer

logger = logging.getLogger(__name__)

# 用户主页：取视频链接 + 标题
_PROFILE_JS = (
    "(()=>{"
    "const out=[];const seen=new Set();"
    "document.querySelectorAll('a[href*=\"/video/\"]').forEach(a=>{"
    "const m=a.href.match(/\\/video\\/(\\d+)/);"
    "if(!m||seen.has(m[1]))return;"
    "seen.add(m[1]);"
    "out.push({aweme_id:m[1],url:a.href,title:(a.innerText||'').trim().slice(0,120)});"
    "});"
    "return JSON.stringify(out);})()"
)

# 视频详情页：发布时间 + 页面标题
_VIDEO_META_JS = (
    "(()=>{const t=document.body?document.body.innerText:'';"
    "const m=t.match(/发布时间：\\s*([0-9]{4}[-/年][0-9]{1,2}[-/月][0-9]{1,2}[^\\n]{0,10})/);"
    "return JSON.stringify({published_at:m?m[1]:'',title:document.title||''});})()"
)


class CdpDomError(RuntimeError):
    """DOM 通道错误（opencli browser 调用失败 / 超时 / 返回错误）。"""


class DouyinDomChannel:
    """抖音 DOM 通道（opencli browser 子命令）。

    只提供 opencli 能稳定拿到的能力：
    - fetch_page_meta(url)：视频页「发布时间：YYYY-MM-DD HH:MM」+ 页面标题
    - fetch_video_links(profile_url)：用户主页的视频链接列表（补快通道的漏）
    """

    # 视频详情页：发布时间 + 页面标题
    _VIDEO_META_JS = (
        "(()=>{const t=document.body?document.body.innerText:'';"
        "const m=t.match(/发布时间：\\s*([0-9]{4}[-/年][0-9]{1,2}[-/月][0-9]{1,2}[^\\n]{0,10})/);"
        "return JSON.stringify({published_at:m?m[1]:'',title:document.title||''});})()"
    )

    # 用户主页：视频链接 + 标题
    _PROFILE_JS = (
        "(()=>{"
        "const out=[];const seen=new Set();"
        "document.querySelectorAll('a[href*=\"/video/\"]').forEach(a=>{"
        "const m=a.href.match(/\\/video\\/(\\d+)/);"
        "if(!m||seen.has(m[1]))return;"
        "seen.add(m[1]);"
        "out.push({aweme_id:m[1],url:a.href,title:(a.innerText||'').trim().slice(0,120)});"
        "});"
        "return JSON.stringify(out);})()"
    )

    def __init__(
        self,
        cdp_endpoint: str | None = None,
        timeout: float = 120.0,
        session: str = "douyin-dom",
        opencli_bin: str = "opencli",
    ) -> None:
        self.cdp_endpoint = cdp_endpoint
        self.timeout = timeout
        self.session = session
        self.opencli_bin = opencli_bin

    # ── opencli 调用 ─────────────────────────────────────────────

    def _run(self, args: list[str]) -> Any:
        """执行 opencli browser 命令，返回解析后的 JSON（失败抛 CdpDomError）。"""
        import json
        import os
        import subprocess

        # 每次 opencli browser 子进程调用前过全局节拍器（与 douyin_adapter.run 同一条速率线）
        get_pacer().wait_interruptible(self.session)
        cmd = [self.opencli_bin, "browser", "--session", self.session, *args]
        env = dict(os.environ)
        env["OPENCLI_BROWSER_COMMAND_TIMEOUT"] = str(int(self.timeout))
        if self.cdp_endpoint:
            env["OPENCLI_CDP_ENDPOINT"] = self.cdp_endpoint
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout + 60, env=env
            )
        except subprocess.TimeoutExpired as exc:
            raise CdpDomError(f"opencli browser 超时: {args[:3]}") from exc
        output = (proc.stdout or "").strip()
        if proc.returncode:
            raise CdpDomError(f"opencli browser 失败: {(proc.stderr or output)[:200]}")
        try:
            data = json.loads(output)
        except json.JSONDecodeError:
            return output
        if isinstance(data, dict) and data.get("ok") is False:
            raise CdpDomError(f"opencli browser 返回错误: {str(data.get('error'))[:200]}")
        return data

    def _eval(self, js: str, url: str, wait_seconds: float = 6.0) -> Any:
        """打开页面 → 等渲染（随机抖动）→ 随机滚动 → eval → 返回值。

        拟人化：
        - 等待时长按 0.7~1.4 倍抖动（6s → 4.2~8.4s），避免固定节奏
        - 60% 概率先做一次随机距离滚动 + 短暂停留，模拟真人浏览
        """
        self._run(["open", url, "--window", "background"])
        time.sleep(wait_seconds * random.uniform(0.7, 1.4))
        if random.random() < 0.6:
            distance = random.randint(300, 1200)
            dwell = random.uniform(0.5, 2.0)
            scroll_js = (
                f"window.scrollBy({{top:{distance},behavior:'smooth'}});"
                f"'scrolled {distance}'"
            )
            try:
                self._run(["eval", scroll_js])
                time.sleep(dwell)
            except CdpDomError:
                # 滚动失败不阻断主流程（页面可能已跳转/关闭）
                pass
        raw = self._run(["eval", js])
        if isinstance(raw, dict):
            return raw.get("data")
        return raw

    # ── 业务能力 ─────────────────────────────────────────────────

    def fetch_video_links(self, profile_url: str, limit: int = 30) -> list[dict[str, Any]]:
        """用户主页 DOM → 视频链接列表（补快通道的漏）。"""
        if not profile_url:
            return []
        raw = self._eval(self._PROFILE_JS, profile_url, wait_seconds=7.0)
        if not raw:
            return []
        try:
            items = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(items, list):
            return []
        out: list[dict[str, Any]] = []
        for row in items:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            aweme_id = str(row.get("aweme_id") or "").strip()
            if not url or not aweme_id:
                continue
            out.append({
                "title": (row.get("title") or "").strip(),
                "url": url,
                "author": "",
                "published_text": "",
                "_aweme_id": aweme_id,
            })
            if len(out) >= limit:
                break
        return out

    def fetch_page_meta(self, url: str) -> dict[str, str]:
        """视频详情页 DOM → {"published_at", "title"}。"""
        if not url:
            return {"published_at": "", "title": ""}
        raw = self._eval(self._VIDEO_META_JS, url, wait_seconds=6.0)
        text = raw if isinstance(raw, str) else ""
        if not text:
            return {"published_at": "", "title": ""}
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"published_at": "", "title": ""}
        if not isinstance(data, dict):
            return {"published_at": "", "title": ""}
        return {
            "published_at": str(data.get("published_at") or ""),
            "title": str(data.get("title") or ""),
        }
