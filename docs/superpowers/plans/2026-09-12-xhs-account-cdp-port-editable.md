# 小红书账号 CDP 端口可编辑实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让配置中心-小红书账号的 CDP 端口可见、可编辑，编辑后旧 Chrome 实例释放，下次操作按新端口启动。

**Architecture:** 后端 `_dump` 加字段 + Update schema 加校验 + update 端点 release 旧实例；前端编辑对话框加表单项（仅编辑模式）。不改新增流程，不改 open-login/check-login 主流程。

**Tech Stack:** FastAPI + SQLAlchemy + pydantic / Vue 3 + Element Plus + Vitest

**关联 spec:** `docs/superpowers/specs/2026-09-12-xhs-account-cdp-port-editable-design.md`

---

## 文件结构

| 文件 | 责任 | 变更类型 |
|---|---|---|
| `backend/app/api/v1/xhs_accounts.py` | `_dump` 加 `cdp_port`；`XhsAccountUpdateIn` 加字段；update 端点处理端口变更 | Modify |
| `backend/tests/test_xhs_accounts_cdp_port.py` | 后端单元测试（7 个测试） | Create |
| `frontend/src/views/SettingsView.vue` | `resetForm` 加 `cdp_port`；编辑对话框加表单项 | Modify |
| `frontend/src/views/SettingsView.spec.ts` | 前端组件测试（3 个新测试） | Modify |
| `tests/test-xhs-account-cdp-port.md` | E2E 测试文档 | Create |

---

### Task 1: 后端 `_dump` 返回 `cdp_port`

**Files:**
- Modify: `backend/app/api/v1/xhs_accounts.py:128-141`
- Test: `backend/tests/test_xhs_accounts_cdp_port.py`

- [ ] **Step 1: 写失败测试**

创建 `backend/tests/test_xhs_accounts_cdp_port.py`：

```python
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
```

- [ ] **Step 2: 跑测试确认失败**

```bash
cd backend && .venv/bin/pytest tests/test_xhs_accounts_cdp_port.py::test_dump_includes_cdp_port -v
```

预期：FAIL，`KeyError: 'cdp_port'` 或断言失败（`items[0]["cdp_port"]` 不存在）。

- [ ] **Step 3: 实现 `_dump` 加字段**

修改 `backend/app/api/v1/xhs_accounts.py` 的 `_dump()` 函数（128-141 行），在 `"platform_user_id"` 后加一行：

```python
def _dump(account: XhsAccount) -> dict[str, Any]:
    return {
        "id": account.id,
        "name": account.name,
        "remark": account.remark,
        "session_name": account.session_name,
        "profile": account.profile,
        "platform_user_id": account.platform_user_id,
        "cdp_port": account.cdp_port,  # 新增
        "login_status": account.login_status,
        "enabled": account.enabled,
        "priority": account.priority,
        "created_at": account.created_at,
        "updated_at": account.updated_at,
    }
```

- [ ] **Step 4: 跑测试确认通过**

```bash
cd backend && .venv/bin/pytest tests/test_xhs_accounts_cdp_port.py::test_dump_includes_cdp_port -v
```

预期：PASS。

- [ ] **Step 5: Commit**

```bash
git add backend/app/api/v1/xhs_accounts.py backend/tests/test_xhs_accounts_cdp_port.py
git commit -m "feat(backend): xhs-accounts _dump 返回 cdp_port 字段

关联 spec: 2026-09-12-xhs-account-cdp-port-editable-design.md §2.1"
```

---

### Task 2: 后端 `XhsAccountUpdateIn` 加 `cdp_port` 字段 + 范围校验

**Files:**
- Modify: `backend/app/api/v1/xhs_accounts.py:105-113`
- Test: `backend/tests/test_xhs_accounts_cdp_port.py`

- [ ] **Step 1: 写失败测试**

在 `backend/tests/test_xhs_accounts_cdp_port.py` 追加：

```python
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
```

- [ ] **Step 2: 跑测试确认失败**

```bash
cd backend && .venv/bin/pytest tests/test_xhs_accounts_cdp_port.py::test_update_accepts_cdp_port tests/test_xhs_accounts_cdp_port.py::test_update_cdp_port_out_of_range_422 -v
```

预期：
- `test_update_accepts_cdp_port` FAIL：`data["cdp_port"]` 仍是 9223（pydantic 丢掉了未知字段）
- `test_update_cdp_port_out_of_range_422` FAIL：返回 200 而非 422（pydantic 没校验）

- [ ] **Step 3: 实现 schema 加字段**

修改 `backend/app/api/v1/xhs_accounts.py` 的 `XhsAccountUpdateIn`（105-113 行）：

```python
class XhsAccountUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    remark: str | None = Field(default=None, max_length=256)
    # 允许事后绑定/改绑 opencli profile；空串 = 清除绑定（回退 session_name 别名）
    profile: str | None = Field(default=None, max_length=64)
    # 高级字段：允许用户事后绑定/修改小红书用户 ID
    platform_user_id: str | None = Field(default=None, max_length=64)
    # CDP 端口：9223-9322 范围（与 chrome_pool._CDP_PORT_START/_CDP_PORT_RANGE 同口径）
    cdp_port: int | None = Field(default=None, ge=9223, le=9322)
    enabled: bool | None = None
    priority: int | None = None
```

- [ ] **Step 4: 跑测试确认部分通过**

```bash
cd backend && .venv/bin/pytest tests/test_xhs_accounts_cdp_port.py::test_update_cdp_port_out_of_range_422 -v
```

预期：`test_update_cdp_port_out_of_range_422` PASS（pydantic 范围校验生效）。

`test_update_accepts_cdp_port` 仍 FAIL（update 端点还没处理 `cdp_port` 字段）。

- [ ] **Step 5: Commit**

```bash
git add backend/app/api/v1/xhs_accounts.py backend/tests/test_xhs_accounts_cdp_port.py
git commit -m "feat(backend): XhsAccountUpdateIn 加 cdp_port 字段（9223-9322 范围校验）

关联 spec: 2026-09-12-xhs-account-cdp-port-editable-design.md §2.2"
```

---

### Task 3: 后端 update 端点处理 `cdp_port` 变更（唯一性 + release 旧实例）

**Files:**
- Modify: `backend/app/api/v1/xhs_accounts.py:183-203`
- Test: `backend/tests/test_xhs_accounts_cdp_port.py`

- [ ] **Step 1: 写失败测试**

在 `backend/tests/test_xhs_accounts_cdp_port.py` 追加：

```python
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
    assert "9224" in resp.json()["detail"]
    assert "账号B" in resp.json()["detail"]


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
```

- [ ] **Step 2: 跑测试确认失败**

```bash
cd backend && .venv/bin/pytest tests/test_xhs_accounts_cdp_port.py::test_update_cdp_port_conflict_409 tests/test_xhs_accounts_cdp_port.py::test_update_cdp_port_releases_old_chrome_instance tests/test_xhs_accounts_cdp_port.py::test_update_cdp_port_same_value_noop tests/test_xhs_accounts_cdp_port.py::test_update_cdp_port_release_failure_still_200 -v
```

预期：
- `test_update_cdp_port_conflict_409` FAIL：返回 200 而非 409
- `test_update_cdp_port_releases_old_chrome_instance` FAIL：`released_sessions == []`（未调用 release）
- `test_update_cdp_port_same_value_noop` PASS（当前实现不改 cdp_port 时不会调 release）
- `test_update_cdp_port_release_failure_still_200` FAIL：`account.cdp_port` 仍是 9223

- [ ] **Step 3: 实现 update 端点处理 cdp_port 变更**

修改 `backend/app/api/v1/xhs_accounts.py` 的 `update_xhs_account` 函数（183-203 行），在 `if payload.priority is not None:` 后加：

```python
@router.put("/{account_id}")
def update_xhs_account(account_id: int, payload: XhsAccountUpdateIn, _: Admin, db: DB) -> dict:
    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    if payload.name is not None:
        account.name = payload.name
    if payload.remark is not None:
        account.remark = payload.remark
    if payload.profile is not None:
        account.profile = payload.profile or None
        _ensure_profile_free(db, account.profile, exclude_id=account.id)
    if payload.platform_user_id is not None:
        account.platform_user_id = payload.platform_user_id or None
    if payload.enabled is not None:
        account.enabled = payload.enabled
    if payload.priority is not None:
        account.priority = payload.priority
    # CDP 端口变更：唯一性校验 + release 旧 Chrome 实例
    if payload.cdp_port is not None and payload.cdp_port != account.cdp_port:
        existing = db.scalar(
            select(XhsAccount).where(
                XhsAccount.cdp_port == payload.cdp_port,
                XhsAccount.id != account.id,
            )
        )
        if existing is not None:
            raise HTTPException(409, f"端口 {payload.cdp_port} 已被账号「{existing.name}」占用")
        try:
            get_global_chrome_pool().release(account.session_name)
        except Exception:  # noqa: BLE001 - release 失败不阻断配置变更
            pass
        account.cdp_port = payload.cdp_port
    db.commit()
    db.refresh(account)
    return {"code": 200, "message": "success", "data": _dump(account)}
```

- [ ] **Step 4: 跑测试确认全部通过**

```bash
cd backend && .venv/bin/pytest tests/test_xhs_accounts_cdp_port.py -v
```

预期：7 个测试全部 PASS。

- [ ] **Step 5: 跑全量后端测试确认无回归**

```bash
cd backend && .venv/bin/pytest tests/test_xhs_accounts.py tests/test_xhs_accounts_profile_routing.py -v
```

预期：已有测试全部 PASS（不改旧行为）。

- [ ] **Step 6: Commit**

```bash
git add backend/app/api/v1/xhs_accounts.py backend/tests/test_xhs_accounts_cdp_port.py
git commit -m "feat(backend): xhs-accounts update 端点支持 cdp_port 变更

- 唯一性校验：其他账号已占用 → 409
- 端口变更时 release 旧 Chrome 实例（失败不阻断）
- 端口不变 → 不 release（幂等）

关联 spec: 2026-09-12-xhs-account-cdp-port-editable-design.md §2.3"
```

---

### Task 4: 前端 `resetForm` 加 `cdp_port` + 编辑对话框加表单项

**Files:**
- Modify: `frontend/src/views/SettingsView.vue:108-113, 644-665`
- Test: `frontend/src/views/SettingsView.spec.ts`

- [ ] **Step 1: 写失败测试**

在 `frontend/src/views/SettingsView.spec.ts` 追加（在 `it('saves profile field when editing an account', ...)` 后）：

```ts
it('xhs-accounts 编辑对话框显示 cdp_port 字段', async () => {
  mocks.xhsAccounts = vi.fn().mockResolvedValue({ data: { data: [
    { id: 1, name: '主账号', session_name: 'main', profile: 'dapsmxcw', cdp_port: 9223, enabled: true, priority: 1, login_status: 'logged_in' },
  ] } })
  mockRoute.query = { tab: 'xhs-accounts' }
  const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
  await flushPromises()

  await wrapper.findAll('button').find((b) => b.text().trim() === '编辑')!.trigger('click')
  await flushPromises()

  const text = document.body.textContent || ''
  expect(text, '编辑对话框应有 CDP 端口 label').toContain('CDP 端口')
  expect(text, '编辑对话框应有端口范围提示').toContain('9223-9322')
})

it('xhs-accounts 新增对话框不显示 cdp_port 字段', async () => {
  mockRoute.query = { tab: 'xhs-accounts' }
  const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
  await flushPromises()

  await wrapper.findAll('button').find((b) => b.text().trim() === '新增账号')!.trigger('click')
  await flushPromises()

  const text = document.body.textContent || ''
  expect(text, '新增对话框不应有 CDP 端口 label').not.toContain('CDP 端口')
})

it('编辑时修改 cdp_port 并保存', async () => {
  const success = vi.spyOn(ElMessage, 'success')
  mocks.xhsAccounts = vi.fn().mockResolvedValue({ data: { data: [
    { id: 1, name: '主账号', session_name: 'main', profile: 'dapsmxcw', cdp_port: 9223, enabled: true, priority: 1, login_status: 'logged_in' },
  ] } })
  mockRoute.query = { tab: 'xhs-accounts' }
  const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
  await flushPromises()

  await wrapper.findAll('button').find((b) => b.text().trim() === '编辑')!.trigger('click')
  await flushPromises()

  // ElInputNumber 的 input 在 .el-input-number 容器内
  const cdpPortInput = document.body.querySelector('.el-form-item:has(.el-input-number) input') as HTMLInputElement
  expect(cdpPortInput, '编辑对话框应有 CDP 端口输入框').toBeTruthy()
  cdpPortInput.value = '9300'
  cdpPortInput.dispatchEvent(new Event('input', { bubbles: true }))
  await flushPromises()

  await wrapper.findAll('button').find((b) => b.text().trim() === '保存')!.trigger('click')
  await flushPromises()

  expect(mocks.updateXhsAccount).toHaveBeenCalled()
  const payload = mocks.updateXhsAccount.mock.calls[0][1] as Record<string, unknown>
  expect(payload.cdp_port).toBe(9300)
  expect(success).toHaveBeenCalledWith('保存成功')
})
```

- [ ] **Step 2: 跑测试确认失败**

```bash
cd frontend && npm run test -- SettingsView.spec.ts --run
```

预期：
- `xhs-accounts 编辑对话框显示 cdp_port 字段` FAIL：不含 "CDP 端口"
- `xhs-accounts 新增对话框不显示 cdp_port 字段` PASS（当前实现本来就不显示）
- `编辑时修改 cdp_port 并保存` FAIL：`payload.cdp_port` 是 undefined

- [ ] **Step 3: 实现 `resetForm` 加字段**

修改 `frontend/src/views/SettingsView.vue` 的 `resetForm()` 函数（108-113 行）：

```ts
function resetForm() {
  Object.keys(form).forEach((key) => delete form[key])
  if (tab.value === 'cities') Object.assign(form, { name: '', recent_filter: '一周内', enabled: true })
  else if (tab.value === 'xhs-accounts') Object.assign(form, { name: '', remark: '', profile: '', platform_user_id: '', cdp_port: null, enabled: true, priority: 0 })
  else Object.assign(form, { platform_user_id: '', username: '', profile_url: '', city_codes: [], enabled: true, max_notes_per_crawl: 0 })
}
```

- [ ] **Step 4: 实现编辑对话框加表单项**

修改 `frontend/src/views/SettingsView.vue` 的 xhs-accounts 编辑对话框（644-665 行），在 `优先级` 表单项后加：

```vue
<template v-else-if="tab === 'xhs-accounts'">
  <ElFormItem label="小红书账号名称">
    <ElInput v-model="form.name" placeholder="例如：主账号 / hanamaki（用来标识账号的友好名）" />
  </ElFormItem>
  <ElFormItem label="小红书账号 ID">
    <ElInput v-model="form.platform_user_id" placeholder="可选；小红书用户 ID，留空可后续扫码时自动读取" />
  </ElFormItem>
  <ElFormItem label="备注"><ElInput v-model="form.remark" placeholder="可选；用于区分账号用途" /></ElFormItem>
  <ElFormItem label="Profile">
    <ElInput v-model="form.profile" placeholder="opencli profile 名（如 dapsmxcw），与账号一对一绑定；留空=用 Session 名别名" />
  </ElFormItem>
  <ElFormItem v-if="editingId" label="CDP 端口">
    <ElInputNumber v-model="form.cdp_port" :min="9223" :max="9322" :step="1" style="width: 100%" placeholder="9223-9322" />
    <div class="form-hint">修改后旧 Chrome 实例会被释放，下次「扫码登录」按新端口启动</div>
  </ElFormItem>
  <ElFormItem label="启用"><ElSwitch v-model="form.enabled" /></ElFormItem>
  <ElFormItem label="优先级"><ElInputNumber v-model="form.priority" :min="0" :step="1" style="width: 100%" /></ElFormItem>
  <ElAlert
    v-if="!editingId"
    type="info"
    show-icon
    :closable="false"
    title="新增后请点击该行的「检查登录」拉起浏览器扫码登录"
    description="系统会自动按账号名称生成唯一的 Session 名（xhs-<账号名>，重名追加 -2/-3），无需手动填写。"
  />
</template>
```

- [ ] **Step 5: 加 `form-hint` 样式**

修改 `frontend/src/views/SettingsView.vue` 的 `<style scoped>` 块（683-689 行），加：

```css
.form-hint { font-size: 12px; color: #909399; margin-top: 4px; line-height: 1.5; }
```

- [ ] **Step 6: 跑测试确认全部通过**

```bash
cd frontend && npm run test -- SettingsView.spec.ts --run
```

预期：所有测试 PASS（含新增 3 个）。

- [ ] **Step 7: Commit**

```bash
git add frontend/src/views/SettingsView.vue frontend/src/views/SettingsView.spec.ts
git commit -m "feat(frontend): xhs-accounts 编辑对话框加 CDP 端口表单项

- 仅编辑模式显示（新增时后端自动分配）
- ElInputNumber 范围 9223-9322
- form-hint 提示改端口会释放旧 Chrome

关联 spec: 2026-09-12-xhs-account-cdp-port-editable-design.md §3"
```

---

### Task 5: E2E 测试文档

**Files:**
- Create: `tests/test-xhs-account-cdp-port.md`

- [ ] **Step 1: 写 E2E 测试文档**

创建 `tests/test-xhs-account-cdp-port.md`：

```markdown
# 小红书账号 CDP 端口可编辑 E2E

**关联 spec:** `docs/superpowers/specs/2026-09-12-xhs-account-cdp-port-editable-design.md`

## 前置

- 后端已启动（`cd backend && uvicorn app.main:app --reload`）
- 前端已启动（`cd frontend && npm run dev`）
- 已有 2 个账号 A（cdp_port=9223）、B（cdp_port=9224）

## 场景 1：表格展示 cdp_port

1. 打开 `http://localhost:5173/settings?tab=xhs-accounts`
2. 断言：A 行 "Profile 端口" 列显示 `9223`，B 行显示 `9224`

## 场景 2：编辑 cdp_port 成功

1. 点 A 行「编辑」→ 改 CDP 端口为 `9300` → 保存
2. 断言：A 行端口列显示 `9300`
3. 点 A 行「扫码登录」→ 断言：Chrome 在 9300 端口启动

验证命令：
```bash
lsof -i :9300 | grep Chrome
```

## 场景 3：cdp_port 冲突

1. 点 A 行「编辑」→ 改 CDP 端口为 `9224`（B 的端口）→ 保存
2. 断言：提示「端口 9224 已被账号「B」占用」

## 场景 4：改端口后旧 Chrome 被释放

1. A 账号先点「扫码登录」启动 Chrome（9223）
2. 编辑 A 的 cdp_port 为 `9300` → 保存
3. 断言：9223 端口无 Chrome 进程

验证命令：
```bash
lsof -i :9223 | grep Chrome  # 应为空
```

## 场景 5：端口越界

1. 点 A 行「编辑」→ 改 CDP 端口为 `9222` → 保存
2. 断言：提示 422 错误（pydantic 范围校验）
```

- [ ] **Step 2: Commit**

```bash
git add tests/test-xhs-account-cdp-port.md
git commit -m "docs(test): 小红书账号 CDP 端口可编辑 E2E 测试文档

关联 spec: 2026-09-12-xhs-account-cdp-port-editable-design.md §5.3"
```

---

### Task 6: 全量测试 + 验收

**Files:**
- 无新文件，仅跑测试

- [ ] **Step 1: 跑全量后端测试**

```bash
cd backend && .venv/bin/pytest -q
```

预期：全部 PASS。

- [ ] **Step 2: 跑全量前端测试**

```bash
cd frontend && npm run test -- --run
```

预期：全部 PASS。

- [ ] **Step 3: 手动验收（按 E2E 文档场景 1-5）**

按 `tests/test-xhs-account-cdp-port.md` 的场景 1-5 手动验证。

- [ ] **Step 4: 更新 TODO.md**

把 `docs/TODO.md` 中「配置中心-小红书账号配置，cdp端口没有展示，点击编辑也不可更改」标 `[x]` 并移入"已完成"区。

- [ ] **Step 5: Commit**

```bash
git add docs/TODO.md
git commit -m "docs(todo): 小红书账号 CDP 端口可编辑已完成

关联 spec: 2026-09-12-xhs-account-cdp-port-editable-design.md"
```

---

## 自审检查

### Spec 覆盖

- [x] §2.1 `_dump` 加 `cdp_port` → Task 1
- [x] §2.2 `XhsAccountUpdateIn` 加字段 + 范围校验 → Task 2
- [x] §2.3 update 端点处理端口变更（唯一性 + release） → Task 3
- [x] §3.1 `resetForm` 加 `cdp_port` → Task 4 Step 3
- [x] §3.2 编辑对话框加表单项 → Task 4 Step 4
- [x] §5.1 后端单元测试（7 个） → Task 1-3
- [x] §5.2 前端组件测试（3 个） → Task 4
- [x] §5.3 E2E 测试文档 → Task 5
- [x] §6 验收标准 → Task 6

### 占位符扫描

无 TBD/TODO/implement later/fill in details。

### 类型一致性

- `cdp_port: int | None`（pydantic） ↔ `cdp_port: number | null`（TypeScript） ↔ `cdp_port: int | None`（SQLAlchemy） — 一致
- `release(session_name: str)` — 与 `ChromePool.release` 签名一致
- `get_global_chrome_pool()` — 与 `chrome_pool.py` 导出一致

### 范围检查

单 subsystem（配置中心-小红书账号），单 plan 可完成。
