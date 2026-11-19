"""TrustedHost 防 DNS rebinding 的安全测试（2026-11-19）。

背景
----
服务只监听 ``127.0.0.1``，但**只监听回环挡不住 DNS rebinding**：
攻击者把 ``evil.com`` 的 DNS 解析到 ``127.0.0.1``，浏览器就认为
``evil.com`` 与 ``http://127.0.0.1:8000`` 同源 →
恶意 JS 可读前端 ``localStorage`` 里的 JWT → 完全接管本地 API
（发起抓取 / 改配置 / 读数据）。

CORS 挡不住这个：同源请求根本不触发 CORS 预检。
唯一有效的防线是 ``TrustedHostMiddleware`` 校验 ``Host`` 头。
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.testclient import TestClient

from app.core.config import Settings


def _client(allowed: list[str]) -> TestClient:
    app = FastAPI()
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed)

    @app.get("/ping")
    def ping() -> dict:
        return {"ok": True}

    return TestClient(app)


class TestTrustedHostBlocksRebinding:
    """恶意 Host 必须被 400 拦截。"""

    @pytest.mark.parametrize(
        "host",
        [
            "evil.com",
            "evil.com:8000",
            "attacker.example.org",
            "127.0.0.1.evil.com",  # 后缀伪装
            "localhost.evil.com",
        ],
    )
    def test_malicious_host_rejected(self, host: str) -> None:
        client = _client(["localhost", "127.0.0.1"])
        resp = client.get("/ping", headers={"Host": host})
        assert resp.status_code == 400, f"恶意 Host {host} 未被拦截（{resp.status_code}）"

    @pytest.mark.parametrize(
        "host",
        ["localhost", "127.0.0.1", "127.0.0.1:8000", "localhost:5173"],
    )
    def test_local_host_allowed(self, host: str) -> None:
        """本机访问（含带端口）必须放行 —— 打包版前端就是这么访问的。"""
        client = _client(["localhost", "127.0.0.1"])
        resp = client.get("/ping", headers={"Host": host})
        assert resp.status_code == 200, f"本地 Host {host} 被误拦（{resp.status_code}）"


class TestTrustedHostConfig:
    """配置项本身的安全约束。"""

    def test_default_contains_local_hosts(self) -> None:
        hosts = Settings().trusted_host_list
        assert "localhost" in hosts
        assert "127.0.0.1" in hosts

    def test_wildcard_not_allowed_by_default(self) -> None:
        """默认白名单绝不能含 '*'（否则等于没有防护）。"""
        assert "*" not in Settings().trusted_host_list

    def test_env_override_reads(self, monkeypatch) -> None:
        monkeypatch.setenv("TRUSTED_HOSTS", "localhost,192.168.1.20")
        hosts = Settings().trusted_host_list
        assert hosts == ["localhost", "192.168.1.20"]


class TestAppWiring:
    """主 app 必须挂上 TrustedHostMiddleware。

    ⚠️ 用**源码静态检查**而不是 ``from app.main import app``：
    导入主 app 会创建全局 FastAPI 实例并注册中间件，污染后续测试的
    全局状态（2026-11-19 实测：导致 test_consecutive_failure_halt 与
    test_chrome_pool 的失败项在轮次间漂移）。
    """

    def test_main_app_has_trusted_host(self) -> None:
        from pathlib import Path

        main_py = Path(__file__).resolve().parents[1] / "app" / "main.py"
        src = main_py.read_text(encoding="utf-8")
        assert "TrustedHostMiddleware" in src, "main.py 未挂 TrustedHostMiddleware"
        assert "allowed_hosts=settings.trusted_host_list" in src, (
            "TrustedHostMiddleware 的 allowed_hosts 未取 settings.trusted_host_list"
        )
