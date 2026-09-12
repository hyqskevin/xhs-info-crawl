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
