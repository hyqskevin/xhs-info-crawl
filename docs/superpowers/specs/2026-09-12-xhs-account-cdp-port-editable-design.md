# 小红书账号 CDP 端口可编辑设计

**日期**：2026-09-12
**状态**：已审核（持续授权）
**关联 TODO**：配置中心-小红书账号配置，cdp端口没有展示，点击编辑也不可更改

## 1. 目标与范围

### 1.1 目标

让配置中心-小红书账号的 CDP 端口可见、可编辑，且编辑后语义清晰（旧实例释放，下次操作按新端口启动）。

### 1.2 范围

- 后端 `_dump()` 返回 `cdp_port` 字段
- 后端 `XhsAccountUpdateIn` 接受 `cdp_port`，含唯一性 + 范围（9223-9322）校验
- 后端 update 端点：cdp_port 变更时 release 旧 Chrome 实例
- 前端编辑对话框新增 "CDP 端口" 表单项（仅编辑模式显示，新增模式仍自动分配）
- 表格列已存在（`Profile 端口`），无需改

### 1.3 非目标

- 不改新增账号的端口分配逻辑（仍由 `_next_available_cdp_port` 自动分配）
- 不允许把 cdp_port 改为 null（清空端口 = 删除账号重建，不支持）
- 不动 `open-login` / `check-login` 主流程

## 2. 后端设计

### 2.1 `_dump()` 加 `cdp_port`

`backend/app/api/v1/xhs_accounts.py` 的 `_dump()` 函数返回字典中新增：

```python
"cdp_port": account.cdp_port,
```

### 2.2 `XhsAccountUpdateIn` 加字段

```python
cdp_port: int | None = Field(default=None, ge=9223, le=9322)
```

pydantic 层做范围校验（9223-9322），超出 → 422。

### 2.3 update 端点处理 cdp_port 变更

```python
if payload.cdp_port is not None and payload.cdp_port != account.cdp_port:
    # 唯一性：其他账号已占用 → 409
    existing = db.scalar(
        select(XhsAccount).where(
            XhsAccount.cdp_port == payload.cdp_port,
            XhsAccount.id != account.id,
        )
    )
    if existing is not None:
        raise HTTPException(409, f"端口 {payload.cdp_port} 已被账号「{existing.name}」占用")
    # 释放旧实例（如果池里有）
    try:
        get_global_chrome_pool().release(account.session_name)
    except Exception:
        pass  # 释放失败不阻断配置变更
    account.cdp_port = payload.cdp_port
```

### 2.4 关键决策

- **不做 `_port_is_free` 探测**：用户指定端口时，可能正打算稍后手动启动 Chrome 占该端口；保存时探测会误报。占用冲突延迟到 `open-login` / `check-login` 时由 `ChromePool.acquire` 报错（已有 `_port_is_free` + `ChromeLaunchError` 链路）。
- **release 失败不阻断**：Chrome 可能已被用户手动 kill，release 抛错不该影响配置保存。
- **不立即启动新 Chrome**：配置变更 ≠ 立即启动，下次 `open-login` 才启动。

### 2.5 错误码

- 422：端口越界（pydantic 自动）
- 409：端口被其他账号占用
- 200：成功（含 release 旧实例失败但 DB 已更新）

## 3. 前端设计

### 3.1 `resetForm()` xhs-accounts 分支加 `cdp_port`

`frontend/src/views/SettingsView.vue`：

```ts
else if (tab.value === 'xhs-accounts') Object.assign(form, { name: '', remark: '', profile: '', platform_user_id: '', cdp_port: null, enabled: true, priority: 0 })
```

### 3.2 编辑对话框加表单项（仅编辑模式显示）

```vue
<ElFormItem v-if="editingId" label="CDP 端口">
  <ElInputNumber v-model="form.cdp_port" :min="9223" :max="9322" :step="1" style="width: 100%" placeholder="9223-9322" />
  <div class="form-hint">修改后旧 Chrome 实例会被释放，下次「扫码登录」按新端口启动</div>
</ElFormItem>
```

### 3.3 关键决策

- **仅编辑模式显示**：新增时端口由后端自动分配，前端不传 `cdp_port`（保持 `null`，后端 `_next_available_cdp_port` 自动分配）。
- **用 `ElInputNumber` 不用 `ElInput`**：自带 min/max 校验 + 数字步进，减少非法输入。
- **加 `form-hint` 提示**：让用户知道改端口会释放旧 Chrome（避免困惑"为什么扫码状态丢了"）。
- **保存时不额外确认**：`ElInputNumber` 的 min/max 已限制范围，唯一性冲突由后端 409 返回，前端 `save()` 已有 `error.response?.data?.detail` 兜底提示。

### 3.4 表格列无需改

现有 "Profile 端口" 列已渲染 `scope.row.cdp_port`，后端 `_dump` 加字段后自动显示。

### 3.5 `openProfilePort` 无需改

点击端口 → `api.openXhsAccountLogin(row.id)` → 后端按 DB 最新 `cdp_port` 启动 Chrome，链路已通。

## 4. 错误处理

### 4.1 后端错误响应

| 场景 | HTTP | detail |
|---|---|---|
| 端口越界（< 9223 或 > 9322） | 422 | pydantic 自动返回 `value_error.number.not_ge` / `not_le` |
| 端口被其他账号占用 | 409 | `端口 9225 已被账号「xxx」占用` |
| 账号不存在 | 404 | `账号不存在`（已有） |
| release 旧实例失败 | 200 | 不报错，仅日志（DB 已更新，Chrome 残留由用户手动清理） |

### 4.2 前端错误展示

- `save()` 已有 `error.response?.data?.detail` 兜底，409/422 会自动显示后端 detail
- 无需额外 try/catch

### 4.3 边界情况

- **用户把端口改成当前值**：`payload.cdp_port != account.cdp_port` 为 False，跳过 release + 更新，直接 200（幂等）
- **用户改成已被自己占用的端口**：不可能（自己改自己，`exclude_id=account.id` 已排除）
- **用户改成池内其他 session 正在用的端口**：允许（DB 唯一性只查 `xhs_accounts` 表，不查 pool 内存态）；下次 `open-login` 时 `ChromePool.acquire(preferred_port=...)` 会因 `_port_is_free` 失败而自动分配新端口（已有兜底逻辑）

## 5. 测试设计

### 5.1 后端单元测试

`backend/tests/test_xhs_accounts_cdp_port.py`（新建）：

```python
def test_dump_includes_cdp_port():
    """_dump 必须返回 cdp_port 字段"""

def test_update_accepts_cdp_port():
    """PUT /xhs-accounts/{id} 接受 cdp_port 字段"""

def test_update_cdp_port_out_of_range_422():
    """cdp_port < 9223 或 > 9322 → 422"""

def test_update_cdp_port_conflict_409():
    """cdp_port 已被其他账号占用 → 409"""

def test_update_cdp_port_releases_old_chrome_instance(monkeypatch):
    """cdp_port 变更时调用 chrome_pool.release(session_name)"""

def test_update_cdp_port_same_value_noop():
    """cdp_port 改为当前值 → 不 release，直接 200"""

def test_update_cdp_port_release_failure_still_200(monkeypatch):
    """release 抛异常 → 仍 200，DB 已更新"""
```

### 5.2 前端组件测试

`frontend/src/views/SettingsView.spec.ts`（追加）：

```ts
it('xhs-accounts 编辑对话框显示 cdp_port 字段', async () => {
  // 打开编辑对话框 → 断言存在 label="CDP 端口" 的 ElFormItem
})

it('xhs-accounts 新增对话框不显示 cdp_port 字段', async () => {
  // 打开新增对话框 → 断言不存在 CDP 端口表单项
})

it('保存时 cdp_port 为空 → 不传该字段', async () => {
  // 编辑模式清空 cdp_port → 断言 payload 不含 cdp_port key
})
```

### 5.3 E2E 测试

`tests/test-xhs-account-cdp-port.md`（新建）：

```markdown
# 小红书账号 CDP 端口可编辑 E2E

## 前置
- 后端 + 前端已启动
- 已有 2 个账号 A（9223）、B（9224）

## 场景 1：表格展示 cdp_port
1. 打开配置中心-小红书账号
2. 断言：A 行 "Profile 端口" 列显示 9223，B 行显示 9224

## 场景 2：编辑 cdp_port 成功
1. 点 A 行「编辑」→ 改 cdp_port 为 9300 → 保存
2. 断言：A 行端口列显示 9300
3. 点 A 行「扫码登录」→ 断言：Chrome 在 9300 端口启动（`lsof -i :9300`）

## 场景 3：cdp_port 冲突
1. 点 A 行「编辑」→ 改 cdp_port 为 9224（B 的端口）→ 保存
2. 断言：提示「端口 9224 已被账号「B」占用」

## 场景 4：改端口后旧 Chrome 被释放
1. A 账号先点「扫码登录」启动 Chrome（9223）
2. 编辑 A 的 cdp_port 为 9300 → 保存
3. 断言：9223 端口无 Chrome 进程（`lsof -i :9223` 为空）
```

### 5.4 测试命令

```bash
cd backend && pytest tests/test_xhs_accounts_cdp_port.py -q
cd frontend && npm run test -- SettingsView.spec.ts --run
```

## 6. 验收标准

- [ ] 配置中心-小红书账号表格 "Profile 端口" 列正确显示 `cdp_port`
- [ ] 编辑对话框显示 "CDP 端口" 表单项（仅编辑模式）
- [ ] 修改 cdp_port 为未占用端口 → 保存成功，表格刷新显示新端口
- [ ] 修改 cdp_port 为其他账号已占用端口 → 409 提示
- [ ] 修改 cdp_port 越界（< 9223 或 > 9322）→ 422 提示
- [ ] 修改 cdp_port 后，旧 Chrome 实例被释放（`lsof -i :<旧端口>` 无进程）
- [ ] 修改 cdp_port 后，点「扫码登录」按新端口启动 Chrome
- [ ] 后端单元测试全部通过
- [ ] 前端组件测试全部通过
- [ ] E2E 测试场景 1-4 全部通过
