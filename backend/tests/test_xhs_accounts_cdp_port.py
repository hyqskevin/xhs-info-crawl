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
