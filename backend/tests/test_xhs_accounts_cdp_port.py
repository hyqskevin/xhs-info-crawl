"""小红书账号 CDP 端口可编辑（spec: 2026-09-12-xhs-account-cdp-port-editable-design.md）。

测试覆盖：
- _dump 返回 cdp_port
- PUT /xhs-accounts/{id} 接受 cdp_port 字段
- 范围校验（9223-9322）→ 422
- 唯一性冲突 → 409
- 端口变更时 release 旧 Chrome 实例
- 端口不变 → 不 release（幂等）
- release 失败 → 仍 200（DB 已更新）
"""
import pytest

from app.core.security import create_access_token
from app.models.xhs_account import XhsAccount


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token({'sub': 'admin', 'role': 'admin', 'permissions': ['*']})}"}


def test_dump_includes_cdp_port(client, db_session):
    """GET /xhs-accounts 返回的账号对象必须包含 cdp_port 字段。"""
    account = XhsAccount(
        name="主账号", session_name="xhs-main", priority=0, enabled=True, cdp_port=9223
    )
    db_session.add(account)
    db_session.commit()

    resp = client.get("/api/v1/xhs-accounts", headers=_auth())
    assert resp.status_code == 200
    items = resp.json()["data"]
    assert len(items) == 1
    assert items[0]["cdp_port"] == 9223


def test_update_accepts_cdp_port(client, db_session):
    """PUT /xhs-accounts/{id} 接受 cdp_port 字段并落库。"""
    account = XhsAccount(
        name="主账号", session_name="xhs-main", priority=0, enabled=True, cdp_port=9223
    )
    db_session.add(account)
    db_session.commit()

    resp = client.put(
        f"/api/v1/xhs-accounts/{account.id}",
        json={"cdp_port": 9300},
        headers=_auth(),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["cdp_port"] == 9300
    db_session.refresh(account)
    assert account.cdp_port == 9300


def test_update_cdp_port_out_of_range_422(client, db_session):
    """cdp_port < 9223 或 > 9322 → 422。"""
    account = XhsAccount(
        name="主账号", session_name="xhs-main", priority=0, enabled=True, cdp_port=9223
    )
    db_session.add(account)
    db_session.commit()

    # 越界下限
    resp = client.put(
        f"/api/v1/xhs-accounts/{account.id}",
        json={"cdp_port": 9222},
        headers=_auth(),
    )
    assert resp.status_code == 422

    # 越界上限
    resp = client.put(
        f"/api/v1/xhs-accounts/{account.id}",
        json={"cdp_port": 9323},
        headers=_auth(),
    )
    assert resp.status_code == 422


def test_update_cdp_port_conflict_409(client, db_session):
    """cdp_port 已被其他账号占用 → 409。"""
    account_a = XhsAccount(
        name="账号A", session_name="xhs-a", priority=0, enabled=True, cdp_port=9223
    )
    account_b = XhsAccount(
        name="账号B", session_name="xhs-b", priority=1, enabled=True, cdp_port=9224
    )
    db_session.add_all([account_a, account_b])
    db_session.commit()

    resp = client.put(
        f"/api/v1/xhs-accounts/{account_a.id}",
        json={"cdp_port": 9224},
        headers=_auth(),
    )
    assert resp.status_code == 409
    assert "9224" in resp.json()["message"]
    assert "账号B" in resp.json()["message"]


def test_update_cdp_port_releases_old_chrome_instance(client, db_session, monkeypatch):
    """cdp_port 变更时调用 chrome_pool.release(session_name)。"""
    account = XhsAccount(
        name="主账号", session_name="xhs-main", priority=0, enabled=True, cdp_port=9223
    )
    db_session.add(account)
    db_session.commit()

    released_sessions = []

    class FakePool:
        def release(self, session_name: str):
            released_sessions.append(session_name)

    monkeypatch.setattr(
        "app.api.v1.xhs_accounts.get_global_chrome_pool", lambda: FakePool()
    )

    resp = client.put(
        f"/api/v1/xhs-accounts/{account.id}",
        json={"cdp_port": 9300},
        headers=_auth(),
    )
    assert resp.status_code == 200
    assert released_sessions == ["xhs-main"]


def test_update_cdp_port_same_value_noop(client, db_session, monkeypatch):
    """cdp_port 改为当前值 → 不 release，直接 200（幂等）。"""
    account = XhsAccount(
        name="主账号", session_name="xhs-main", priority=0, enabled=True, cdp_port=9223
    )
    db_session.add(account)
    db_session.commit()

    released_sessions = []

    class FakePool:
        def release(self, session_name: str):
            released_sessions.append(session_name)

    monkeypatch.setattr(
        "app.api.v1.xhs_accounts.get_global_chrome_pool", lambda: FakePool()
    )

    resp = client.put(
        f"/api/v1/xhs-accounts/{account.id}",
        json={"cdp_port": 9223},
        headers=_auth(),
    )
    assert resp.status_code == 200
    assert released_sessions == []  # 未调用 release


def test_update_cdp_port_release_failure_still_200(client, db_session, monkeypatch):
    """release 抛异常 → 仍 200，DB 已更新。"""
    account = XhsAccount(
        name="主账号", session_name="xhs-main", priority=0, enabled=True, cdp_port=9223
    )
    db_session.add(account)
    db_session.commit()

    class FakePool:
        def release(self, session_name: str):
            raise RuntimeError("Chrome 已被用户手动 kill")

    monkeypatch.setattr(
        "app.api.v1.xhs_accounts.get_global_chrome_pool", lambda: FakePool()
    )

    resp = client.put(
        f"/api/v1/xhs-accounts/{account.id}",
        json={"cdp_port": 9300},
        headers=_auth(),
    )
    assert resp.status_code == 200
    db_session.refresh(account)
    assert account.cdp_port == 9300
