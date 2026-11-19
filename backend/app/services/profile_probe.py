"""Chrome profile 登录态**无副作用**探测（2026-11-10 新增）。

问题背景
--------
仪表盘启动时自动扫描 Chrome profile、或用户在账号管理页点 CDP 端口时，走的都是
``adapter.check_login(foreground=True)``：
- ``foreground=True`` → 把 Chrome 窗口拉到前台
- eval 在 about:blank 上执行 → ``parse_err`` → 触发 ``_open_page_and_wait()`` →
  **再开一个新 tab**（且按 2026-09-04 的设计「保留不关」作为常驻页）
→ 每次探测都留下 1 个 tab，累积成 6-8 个 about:blank 空白页。

本模块提供**纯只读**探测：
- 直接用 CDP（``/json/list`` + ``Runtime.evaluate``）读现有 tab 的 localStorage
- **不开任何页面、不改任何 tab、不拉前台**
- 顺带统计并可清理 about:blank 垃圾页

用法
----
>>> result = probe_profile_login("http://127.0.0.1:9223")
>>> result["logged_in"], result["reason"], result["blank_tabs"]
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

# 小红书 SPA 写入 localStorage 的登录 token key
_TOKEN_KEY = "RWP_LOGIN_TOKEN"

# 读取登录态的 JS（与 opencli_adapter.check_login 的 eval 脚本保持一致）
_EVAL_LOGIN = (
    "(function(){try{"
    f"var raw=localStorage.getItem('{_TOKEN_KEY}');"
    "if(!raw) return JSON.stringify({logged_in:false,reason:'no_token'});"
    "var p=JSON.parse(raw);"
    "return JSON.stringify({logged_in:true,uid:p.uid,expiredAt:p.expiredAt});"
    "}catch(e){return JSON.stringify({logged_in:false,reason:'parse_err'});"
    "}})()"
)


def _http_json(url: str, timeout: float = 3.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def cdp_alive(cdp_endpoint: str | None, timeout: float = 2.0) -> bool:
    """该 CDP 端点是否有活着的 Chrome 实例（只读探活）。

    2026-11-10 新增：诊断层需要判断「账号绑定的 Chrome 实例是否真的在跑」。
    之前用 ``chrome_pool.get(session_name).alive()`` 判断，但实例是 opencli
    daemon 托管的（不是 ChromePool 拉起的），内存池里根本没有 → 永远返回
    False → 仪表盘账号状态全错。

    这里直接打 ``/json/version``，只要 Chrome 在监听就返回 True。
    """
    if not cdp_endpoint:
        return False
    base = cdp_endpoint.rstrip("/")
    try:
        version = _http_json(f"{base}/json/version", timeout=timeout)
    except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
        return False
    return isinstance(version, dict) and bool(version.get("webSocketDebuggerUrl"))


def list_tabs(cdp_endpoint: str, timeout: float = 3.0) -> list[dict[str, Any]]:
    """列出该 CDP 实例的所有 page tab（只读）。"""
    base = cdp_endpoint.rstrip("/")
    try:
        targets = _http_json(f"{base}/json/list", timeout=timeout)
    except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
        return []
    if not isinstance(targets, list):
        return []
    return [t for t in targets if isinstance(t, dict) and t.get("type") == "page"]


def _eval_in_tab(tab: dict[str, Any], expression: str, timeout: float = 3.0) -> Any:
    ws_url = tab.get("webSocketDebuggerUrl")
    if not ws_url:
        return None
    try:
        import websocket  # websocket-client
    except ImportError:
        return None
    try:
        ws = websocket.create_connection(ws_url, timeout=timeout)
    except OSError:
        return None
    try:
        ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "returnByValue": True},
        }))
        raw = ws.recv()
        msg = json.loads(raw)
        return msg.get("result", {}).get("result", {}).get("value")
    except Exception:  # noqa: BLE001 - 探测失败即视为无结果
        return None
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass



def _read_cookies(cdp_endpoint: str, timeout: float = 3.0) -> list[dict[str, Any]]:
    """经 CDP ``Storage.getCookies`` 读浏览器全部 cookie（只读）。"""
    base = cdp_endpoint.rstrip("/")
    try:
        version = _http_json(f"{base}/json/version", timeout=timeout)
    except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
        return []
    ws_url = version.get("webSocketDebuggerUrl")
    if not ws_url:
        return []
    try:
        import websocket  # websocket-client
    except ImportError:
        return []
    try:
        ws = websocket.create_connection(ws_url, timeout=timeout)
    except OSError:
        return []
    try:
        ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        raw = ws.recv()
        msg = json.loads(raw)
        cookies = msg.get("result", {}).get("cookies", [])
        return [c for c in cookies if isinstance(c, dict)]
    except Exception:  # noqa: BLE001
        return []
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass

def probe_profile_login(cdp_endpoint: str | None, timeout: float = 3.0) -> dict[str, Any]:
    """无副作用探测 profile 登录态。

    返回::

        {
          "logged_in": bool,
          "reason": str | None,        # no_token / parse_err / no_instance / expired
          "uid": str | None,
          "tabs": int,                 # page tab 总数
          "blank_tabs": int,           # about:blank 页数（垃圾页指标）
          "xiaohongshu_tabs": int,     # 小红书页数
        }

    **绝不**打开页面 / 新建 tab / 拉前台 / 关闭 tab。
    """
    result: dict[str, Any] = {
        "logged_in": False,
        "reason": None,
        "uid": None,
        "tabs": 0,
        "blank_tabs": 0,
        "xiaohongshu_tabs": 0,
        "cookie_count": 0,
    }
    if not cdp_endpoint:
        result["reason"] = "no_instance"
        return result

    # 2026-11-10 修复：**不能**用「无 page tab」判定实例不存在。
    # Chrome 活着但所有窗口/标签都被关掉时（实测 9223：1 个 target / 0 个 page），
    # 登录 cookie 依然在 profile 里 —— 提前返回 no_instance 会让仪表盘
    # 把「活着且已登录」误报成「Chrome 未运行」。
    # 判据改为：CDP 端点不可达 才算 no_instance。
    if not cdp_alive(cdp_endpoint, timeout=timeout):
        result["reason"] = "no_instance"
        return result

    tabs = list_tabs(cdp_endpoint, timeout=timeout)
    result["tabs"] = len(tabs)

    blanks = [t for t in tabs if str(t.get("url", "")).strip() in ("about:blank", "chrome://newtab/", "")]
    xhs = [t for t in tabs if "xiaohongshu.com" in str(t.get("url", ""))]
    result["blank_tabs"] = len(blanks)
    result["xiaohongshu_tabs"] = len(xhs)

    # ① cookie 判定（主）：小红书登录态的权威依据是 web_session / id_token cookie。
    #    CDP Storage.getCookies 读得到 HttpOnly cookie，比 localStorage 更可靠
    #    （localStorage 的 RWP_LOGIN_TOKEN 只在 SPA 加载后才写入，404/空白页读不到）。
    xhs_cookies = [
        c for c in _read_cookies(cdp_endpoint, timeout=timeout)
        if "xiaohongshu" in str(c.get("domain", ""))
    ]
    cookie_names = {str(c.get("name")) for c in xhs_cookies}
    result["cookie_count"] = len(xhs_cookies)
    if "web_session" in cookie_names or "id_token" in cookie_names:
        result["logged_in"] = True
        result["reason"] = "cookie_present"

    # ② localStorage 补充（拿 uid + token 过期时间）
    candidates = xhs or tabs
    for tab in candidates:
        raw = _eval_in_tab(tab, _EVAL_LOGIN, timeout=timeout)
        if not raw:
            continue
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("logged_in"):
            result["logged_in"] = True
            result["reason"] = result.get("reason") or "local_storage"
            result["uid"] = data.get("uid")
            # token 过期判定（与 opencli_adapter._is_token_expired 语义一致）
            expired_at = data.get("expiredAt")
            if expired_at:
                try:
                    ts = int(expired_at)
                    if ts > 0 and ts < 10**13:  # 毫秒
                        ts //= 1000
                    if ts > 0 and ts < 2_000_000_000:  # 秒级且已过期
                        import time
                        if ts < time.time():
                            result["logged_in"] = False
                            result["reason"] = "expired"
                            result["uid"] = None
                            return result
                except (TypeError, ValueError):
                    pass
            return result

    if not result["logged_in"]:
        result["reason"] = "no_token"
    return result


def close_blank_tabs(cdp_endpoint: str | None, timeout: float = 3.0) -> dict[str, Any]:
    """清理该实例里的 about:blank 垃圾页（只关空白页，不碰小红书页）。

    返回 ``{"closed": int, "remaining": int}``。
    """
    out = {"closed": 0, "remaining": 0}
    if not cdp_endpoint:
        return out
    tabs = list_tabs(cdp_endpoint, timeout=timeout)
    blanks = [t for t in tabs if str(t.get("url", "")).strip() in ("about:blank", "chrome://newtab/", "")]
    out["remaining"] = len(blanks)
    for tab in blanks:
        target_id = tab.get("id")
        if not target_id:
            continue
        try:
            # /json/close 返回纯文本 "Target is closing"，不是 JSON → 不用 _http_json
            req = urllib.request.Request(
                f"{cdp_endpoint.rstrip('/')}/json/close/{target_id}", method="GET"
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read()
            out["closed"] += 1
        except Exception:  # noqa: BLE001
            continue
    out["remaining"] = max(0, out["remaining"] - out["closed"])
    return out


# Browser Bridge 扩展 ID（vendor/opencli-extension）
_OPENCLI_EXTENSION_ID = "ildkmabpimmkaediidaifkhjpohdnifk"
# 扩展在 chrome.storage.local 里登记自己的 contextId —— 该实例向 opencli daemon
# 注册的真实身份（权威来源，不受 opencli alias 注册表可能过期影响）
_CONTEXT_ID_STORAGE_KEY = "opencli_context_id_v1"


def read_live_context_id(cdp_endpoint: str | None, timeout: float = 5.0) -> str | None:
    """读取该 Chrome 实例里 opencli 扩展登记的**真实** contextId。

    为什么需要（2026-11-10 修复「profile 绑反」）：
    --------------------------------------------
    ``opencli profile list`` 返回的 ``alias`` 来自 opencli 本地注册表
    ``~/.opencli/browser-profiles.json``，这是**手工/历史写入**的映射，
    可能与实际运行的 Chrome 实例脱节（实测：注册表里 ``dapsmxcw`` 顶着
    ``xhs-account-2`` 的别名，但它实际连的是 ``xhs-account-1`` 的 Chrome 实例）。

    而扩展自己会在 ``chrome.storage.local`` 里写 ``opencli_context_id_v1``，
    每次连上 daemon 都刷新 —— **这才是该实例身份的唯一权威来源**。

    实现：CDP ``Target.getTargets`` 找扩展的 service_worker →
    ``Target.attachToTarget`` → 在该 session 里 eval
    ``chrome.storage.local.get('opencli_context_id_v1')``。

    **只读**：不打开页面、不新建 tab、不改任何状态。任何异常一律返回 ``None``。
    """
    if not cdp_endpoint:
        return None
    base = cdp_endpoint.rstrip("/")
    try:
        version = _http_json(f"{base}/json/version", timeout=timeout)
    except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
        return None
    ws_url = version.get("webSocketDebuggerUrl")
    if not ws_url:
        return None
    try:
        import websocket  # websocket-client
    except ImportError:
        return None
    try:
        ws = websocket.create_connection(ws_url, timeout=timeout)
    except OSError:
        return None

    session_id: str | None = None
    try:
        # ① 找扩展 service_worker
        ws.send(json.dumps({"id": 1, "method": "Target.getTargets"}))
        msg = json.loads(ws.recv())
        targets = msg.get("result", {}).get("targetInfos", [])
        worker = next(
            (
                t for t in targets
                if t.get("type") == "service_worker" and _OPENCLI_EXTENSION_ID in str(t.get("url", ""))
            ),
            None,
        )
        if worker is None:
            return None

        # ② attach 到该 worker（flatten 模式 → 后续命令需带 sessionId）
        ws.send(json.dumps({
            "id": 2,
            "method": "Target.attachToTarget",
            "params": {"targetId": worker["targetId"], "flatten": True},
        }))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 2:
                session_id = msg.get("result", {}).get("sessionId")
                break
        if not session_id:
            return None

        # ③ 在该 session 内读 chrome.storage.local
        expr = (
            "new Promise(r=>chrome.storage.local.get("
            f"'{_CONTEXT_ID_STORAGE_KEY}',v=>r(JSON.stringify(v))))"
        )
        ws.send(json.dumps({
            "id": 3,
            "method": "Runtime.evaluate",
            "sessionId": session_id,
            "params": {"expression": expr, "awaitPromise": True, "returnByValue": True},
        }))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 3:
                raw = msg.get("result", {}).get("result", {}).get("value")
                if not raw:
                    return None
                try:
                    data = json.loads(raw) if isinstance(raw, str) else raw
                except (json.JSONDecodeError, TypeError):
                    return None
                if isinstance(data, dict):
                    value = data.get(_CONTEXT_ID_STORAGE_KEY)
                    return str(value) if value else None
                return None
    except Exception:  # noqa: BLE001 - 探测失败即视为拿不到 contextId
        return None
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass

