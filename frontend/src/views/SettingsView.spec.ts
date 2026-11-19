import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage, ElMessageBox } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import SettingsView from './SettingsView.vue'

const { mockRoute, mockRouter } = vi.hoisted(() => ({
  mockRoute: {
    query: {} as Record<string, any>,
    path: '/settings',
    fullPath: '/settings',
    meta: { title: '配置中心' },
  },
  mockRouter: { push: vi.fn(), replace: vi.fn() },
}))
vi.mock('vue-router', () => ({
  useRoute: () => mockRoute,
  useRouter: () => mockRouter,
}))

const mocks = vi.hoisted(() => ({
  settings: vi.fn().mockImplementation((kind: string) => Promise.resolve({ data: { data: kind === 'cities'
    ? [{ id: 1, name: '宁波', code: 'nb', keywords: ['周末活动', '展览'], recent_filter: '一周内', enabled: true }]
    : [] } })),
  createSetting: vi.fn(),
  updateSetting: vi.fn(),
  deleteSetting: vi.fn(),
  downloadBloggerTemplate: vi.fn(),
  importBloggers: vi.fn(),
  xhsAccounts: vi.fn().mockResolvedValue({ data: { data: [
    { id: 1, name: '主账号', remark: '日常', session_name: 'main', enabled: true, priority: 1, login_status: 'logged_in' },
    { id: 2, name: '备用账号', remark: '', session_name: 'backup', enabled: false, priority: 2, login_status: 'logged_out' },
  ] } }),
  createXhsAccount: vi.fn().mockResolvedValue({ data: { data: { id: 99, name: '新账号', session_name: 'new', enabled: true, priority: 3 } } }),
  updateXhsAccount: vi.fn().mockResolvedValue({ data: { data: {} } }),
  deleteXhsAccount: vi.fn().mockResolvedValue({ data: { data: {} } }),
  openXhsAccountLogin: vi.fn().mockResolvedValue({ data: { data: { session: 'main' } } }),
  // 2026-11-10：点击 cdp_port 改为纯 CDP 只读探测（不再拉起 Chrome 窗口，避免残留空白页）
  xhsAccountProfileProbe: vi.fn().mockResolvedValue({ data: { data: { logged_in: true, reason: null, cdp_port: 9223, blank_tabs: 0 } } }),
  cleanupXhsAccountBlankTabs: vi.fn().mockResolvedValue({ data: { data: { closed: 0 } } }),
  checkXhsAccountLogin: vi.fn().mockResolvedValue({ data: { data: { id: 1, name: '主账号', remark: '日常', session_name: 'main', enabled: true, priority: 1, login_status: 'logged_in', logged_in: true, raw: { username: '小红' } } } }),
  keywordGroups: vi.fn().mockResolvedValue({ data: { data: { items: [] } } }),
  bloggerGroups: vi.fn().mockResolvedValue({ data: { data: { items: [] } } }),
  systemConfig: vi.fn().mockResolvedValue({ data: { data: {
    minimax_api_key: '', minimax_base_url: 'https://api.minimaxi.com/v1', minimax_model: 'MiniMax-M3',
    minimax_timeout_seconds: 180, ocr_enabled: false, ocr_language: 'ch', ocr_min_confidence: 0.5,
    pipeline_stage_max_retries: 2, pipeline_stage_retry_delay_seconds: 2,
    xhs_search_target_count: 50, xhs_search_scroll_max_rounds: 8, xhs_scroll_pixels: 800,
    xhs_scroll_stagnant_rounds: 2, search_limit: 50, weekly_search_limit: 500,
    consecutive_note_failure_limit: 3, activity_future_window_days: 60,
    schedule_consecutive_fail_limit: 3, schedule_retry_interval_minutes: 60,
    opencli_bin: 'opencli',
  } } }),
  updateSystemConfig: vi.fn().mockResolvedValue({ data: { data: {} } }),
}))
vi.mock('@/api/client', () => ({ api: mocks }))

afterEach(() => { document.body.innerHTML = ''; vi.clearAllMocks(); mocks.settings.mockReset(); mocks.keywordGroups.mockReset(); mocks.bloggerGroups.mockReset() })
beforeEach(() => {
  mockRoute.query = {}
  mockRoute.path = '/settings'
  mockRoute.fullPath = '/settings'
  // 重置关键 mock 的实现,避免上一个测试 mockImplementation 污染下一个测试
  // (vi.clearAllMocks 只清调用记录,不重置实现)
  mocks.settings.mockReset()
  mocks.keywordGroups.mockReset()
  mocks.bloggerGroups.mockReset()
  // 默认行为:cities 返回 1 个,其他返回空
  mocks.settings.mockImplementation((kind: string) => Promise.resolve({ data: { data: kind === 'cities'
    ? [{ id: 1, name: '宁波', code: 'nb', keywords: ['周末活动', '展览'], recent_filter: '一周内', enabled: true }]
    : [] } }))
  mocks.keywordGroups.mockResolvedValue({ data: { data: { items: [] } } })
  mocks.bloggerGroups.mockResolvedValue({ data: { data: { items: [] } } })
})

describe('SettingsView', () => {
  it('defaults to cities tab when no query', async () => {
    mockRoute.query = {}
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(mocks.settings).toHaveBeenCalledWith('cities')
    expect(wrapper.text()).toContain('新增城市')
    expect(wrapper.text()).not.toContain('下载模板')
    expect(wrapper.text()).not.toContain('批量导入')
  })

  it('reads tab from route query', async () => {
    mocks.settings.mockImplementation((kind: string) => Promise.resolve({ data: { data: kind === 'cities'
      ? [{ id: 1, name: '宁波', code: 'nb', keywords: [], recent_filter: '一周内', enabled: true }]
      : [{ id: 100, username: '博主A', profile_url: 'https://xhs/u/A', city_codes: ['nb'], enabled: true }] } }))
    mockRoute.query = { tab: 'bloggers' }

    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(mocks.settings).toHaveBeenCalledWith('bloggers')
    expect(wrapper.text()).toContain('博主A')
    expect(wrapper.text()).toContain('下载模板')
    expect(wrapper.text()).toContain('批量导入')
    expect(wrapper.text()).not.toContain('新增城市')
  })

  it('shows city recent filter without exposing internal code', async () => {
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(mocks.settings).toHaveBeenCalledWith('cities')
    expect(wrapper.text()).toContain('宁波')
    expect(wrapper.text()).toContain('一周内')
    expect(wrapper.text()).toContain('编辑')
    expect(wrapper.text()).not.toContain('城市代码')
    expect(wrapper.text()).not.toContain('关键词配置')
  })

  it('opens one city form with supported XHS time ranges', async () => {
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()
    await wrapper.findAll('button').find((button) => button.text().includes('新增城市'))!.trigger('click')
    await flushPromises()

    expect(document.body.textContent).toContain('新增城市')
    expect(document.body.textContent).toContain('抓取时间范围')
    expect(document.body.textContent).not.toContain('城市代码')
  })

  it('submits a blogger without platform_user_id and profile_url', async () => {
    mocks.createSetting.mockResolvedValue({ data: { data: { id: 99, username: 'xhs_user', city_codes: ['nb'], enabled: true } } })
    mocks.settings.mockImplementation((kind: string) => Promise.resolve({ data: { data: kind === 'cities'
      ? [{ id: 1, name: '宁波', code: 'nb', keywords: [], recent_filter: '一周内', enabled: true }]
      : [] } }))
    mockRoute.query = { tab: 'bloggers' }

    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()
    await wrapper.findAll('button').find((b) => b.text().includes('新增博主'))!.trigger('click')
    await flushPromises()

    const inputs = document.body.querySelectorAll('input')
    let usernameInput: HTMLInputElement | undefined
    for (const input of Array.from(inputs)) {
      const formItem = input.closest('.el-form-item')
      if (formItem?.textContent?.includes('博主名称')) {
        usernameInput = input as HTMLInputElement
        break
      }
    }
    usernameInput!.value = 'xhs_user'
    usernameInput!.dispatchEvent(new Event('input', { bubbles: true }))

    await wrapper.findAll('button').find((b) => b.text().trim() === '保存')!.trigger('click')
    await flushPromises()

    const call = mocks.createSetting.mock.calls.find((c) => c[0] === 'bloggers')!
    const payload = call[1]
    expect(payload.platform_user_id === '' || payload.platform_user_id == null).toBe(true)
    expect(payload.username).toBe('xhs_user')
    expect(payload.city_codes).toEqual([])
  })

  it('renders blogger list with city tag from city_codes array', async () => {
    mocks.settings.mockImplementation((kind: string) => Promise.resolve({ data: { data: kind === 'cities'
      ? [
          { id: 1, name: '宁波', code: 'nb', keywords: [], recent_filter: '一周内', enabled: true },
          { id: 2, name: '上海', code: 'city-99f1e469', keywords: [], recent_filter: '一周内', enabled: true },
        ]
      : [
          { id: 100, username: '博主A', profile_url: 'https://xhs/u/A', city_codes: ['nb', 'city-99f1e469'], enabled: true },
          { id: 101, username: '博主B', profile_url: 'https://xhs/u/B', city_codes: [], enabled: true },
        ] } }))
    mockRoute.query = { tab: 'bloggers' }

    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const text = document.body.textContent || ''
    expect(text).toContain('博主A')
    expect(text).toContain('博主B')
    expect(text).toContain('宁波')
    expect(text).toContain('上海')
    expect(text).toContain('未关联')
  })

  it('shows template download and batch import only on blogger tab', async () => {
    mockRoute.query = { tab: 'bloggers' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(wrapper.text()).toContain('下载模板')
    expect(wrapper.text()).toContain('批量导入')
  })

  it('uploads one blogger file with loading and refreshes after success', async () => {
    let resolveImport!: (value: unknown) => void
    mocks.importBloggers.mockImplementationOnce(() => new Promise((resolve) => { resolveImport = resolve }))
    const success = vi.spyOn(ElMessage, 'success')
    mockRoute.query = { tab: 'bloggers' }

    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()
    const upload = wrapper.findComponent({ name: 'ElUpload' })
    const file = new File(['content'], 'bloggers.xlsx')

    const importing = upload.props('onChange')({ raw: file })
    await wrapper.vm.$nextTick()

    expect(mocks.importBloggers).toHaveBeenCalledWith(file)
    expect(wrapper.findAll('button').find((button) => button.text().includes('批量导入'))!.classes()).toContain('is-loading')

    resolveImport({ data: { data: { created: 2, updated: 1, total: 3 } } })
    await importing
    await flushPromises()

    expect(success).toHaveBeenCalledWith('导入成功：新增 2，更新 1')
    expect(mocks.settings.mock.calls.filter((call) => call[0] === 'bloggers').length).toBeGreaterThanOrEqual(2)
  })

  it('shows the backend row error when batch import fails', async () => {
    mocks.importBloggers.mockRejectedValueOnce({ response: { data: { message: '第3行：不存在城市：杭州' } } })
    const error = vi.spyOn(ElMessage, 'error')
    mockRoute.query = { tab: 'bloggers' }

    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    await wrapper.findComponent({ name: 'ElUpload' }).props('onChange')({ raw: new File(['bad'], 'bloggers.csv') })
    await flushPromises()

    expect(error).toHaveBeenCalledWith('第3行：不存在城市：杭州')
  })

  it('shows system config tab with grouped sections', async () => {
    mockRoute.query = { tab: 'system-config' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(mocks.systemConfig).toHaveBeenCalled()
    const text = document.body.textContent || ''
    expect(text).toContain('系统配置')
    expect(text).toContain('活动识别模型')
    expect(text).toContain('PaddleOCR')
    expect(text).toContain('单笔记流水线重试')
    expect(text).toContain('小红书滚动策略')
    expect(text).toContain('抓取工具')
    expect(text).toContain('opencli 路径')
    expect(text).toContain('抓取数量')
    expect(text).toContain('保存配置')
    expect(text).toContain('重置')
  })

  it('renders opencli_bin input and sends value on save', async () => {
    mockRoute.query = { tab: 'system-config' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const input = wrapper.find('input[placeholder="opencli"]')
    expect(input.exists()).toBe(true)
    await input.setValue('/Users/kevin_w/.nvm/versions/node/v22.18.0/bin/opencli')

    const saveButton = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('保存配置'))!
    saveButton.dispatchEvent(new Event('click'))
    await flushPromises()

    expect(mocks.updateSystemConfig).toHaveBeenCalled()
    const payload = mocks.updateSystemConfig.mock.calls[0]?.[0] as Record<string, unknown>
    expect(payload.opencli_bin).toBe('/Users/kevin_w/.nvm/versions/node/v22.18.0/bin/opencli')
  })

  it('saves system config and shows success message', async () => {
    const success = vi.spyOn(ElMessage, 'success')
    mockRoute.query = { tab: 'system-config' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const saveButton = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('保存配置'))!
    saveButton.dispatchEvent(new Event('click'))
    await flushPromises()

    expect(mocks.updateSystemConfig).toHaveBeenCalled()
    expect(success).toHaveBeenCalledWith('系统配置已保存，重启服务后生效')
    success.mockRestore()
  })

  it('hides add button on system config tab', async () => {
    mockRoute.query = { tab: 'system-config' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(wrapper.text()).not.toContain('新增城市')
    expect(wrapper.text()).not.toContain('新增博主')
  })

  it('shows schedule circuit breaker global inputs and serializes them on save', async () => {
    mockRoute.query = { tab: 'system-config' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    // 表单标题 + 两个新表单项可见
    const text = document.body.textContent || ''
    expect(text).toContain('定时任务熔断')
    expect(text).toContain('连续失败阈值（次）')
    expect(text).toContain('冷却重启间隔（分钟）')

    // 触发保存:mocks.updateSystemConfig 会拿到 schedule_* 字段
    const saveButton = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('保存配置'))!
    saveButton.dispatchEvent(new Event('click'))
    await flushPromises()

    expect(mocks.updateSystemConfig).toHaveBeenCalled()
    const payload = mocks.updateSystemConfig.mock.calls[0]?.[0] as Record<string, unknown>
    // handleSave 会过滤掉空字符串/falsy,String(3) / String(60) 都会被收录
    expect('schedule_consecutive_fail_limit' in payload).toBe(true)
    expect('schedule_retry_interval_minutes' in payload).toBe(true)
  })

  it('loads xhs-accounts tab and renders account table with name/remark/session/login/enabled/priority', async () => {
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(mocks.xhsAccounts).toHaveBeenCalled()
    const text = document.body.textContent || ''
    expect(text).toContain('主账号')
    expect(text).toContain('备用账号')
    expect(text).toContain('main')
    expect(text).toContain('backup')
    expect(text).toContain('检测环境')
    expect(text).toContain('新增账号')
  })

  it('shows login status tag for xhs accounts', async () => {
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const text = document.body.textContent || ''
    // logged_in 显示「已登录」，logged_out 显示「未登录」
    expect(text).toContain('已登录')
    expect(text).toContain('未登录')
  })

  it('creates a new xhs account via api.createXhsAccount', async () => {
    const success = vi.spyOn(ElMessage, 'success')
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    await wrapper.findAll('button').find((b) => b.text().includes('新增账号'))!.trigger('click')
    await flushPromises()

    // 填写名称
    const inputs = document.body.querySelectorAll('input')
    let nameInput: HTMLInputElement | undefined
    for (const input of Array.from(inputs)) {
      const formItem = input.closest('.el-form-item')
      if (formItem?.textContent?.includes('账号名称')) {
        nameInput = input as HTMLInputElement
        break
      }
    }
    nameInput!.value = '新账号'
    nameInput!.dispatchEvent(new Event('input', { bubbles: true }))

    await wrapper.findAll('button').find((b) => b.text().trim() === '保存')!.trigger('click')
    await flushPromises()

    expect(mocks.createXhsAccount).toHaveBeenCalled()
    const payload = mocks.createXhsAccount.mock.calls[0][0]
    expect(payload.name).toBe('新账号')
    expect(success).toHaveBeenCalledWith('保存成功')
  })

  it('no longer renders the standalone 检测登录 button (auto-check after 扫码登录)', async () => {
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    // 「检测登录」按钮已删除：登录检测由扫码登录/点端口后的自动轮询承担（画布块3.1）
    const checkButton = wrapper.findAll('button').find((b) => b.text().includes('检测登录'))
    expect(checkButton, '「检测登录」按钮应已移除').toBeUndefined()
    expect(mocks.checkXhsAccountLogin).not.toHaveBeenCalled()
  })

  it('checks chrome/extension environment when clicking 检测环境 button', async () => {
    mocks.xhsAccountExtensionStatus = vi.fn().mockResolvedValue({
      data: { data: { chrome_running: true, extension_installed: true, profile_alias: 'main', profile_connected: true, cdp_port: 9223, session_name: 'main' } },
    })
    const success = vi.spyOn(ElMessage, 'success')
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const envButton = wrapper.findAll('button').find((b) => b.text().includes('检测环境'))
    expect(envButton, 'xhs-accounts 表应有「检测环境」按钮').toBeTruthy()
    await envButton!.trigger('click')
    await flushPromises()

    expect(mocks.xhsAccountExtensionStatus).toHaveBeenCalledWith(1)
    expect(success).toHaveBeenCalledWith(expect.stringContaining('Chrome 运行中'))
    expect(success).toHaveBeenCalledWith(expect.stringContaining('扩展已加载'))
    expect(success).toHaveBeenCalledWith(expect.stringContaining('opencli 插件已连接'))
  })

  it('renders profile column with bound profile and 未绑定 placeholder', async () => {
    mocks.xhsAccounts = vi.fn().mockResolvedValue({ data: { data: [
      { id: 1, name: '主账号', session_name: 'main', profile: 'dapsmxcw', cdp_port: 9223, enabled: true, priority: 1, login_status: 'logged_in' },
      { id: 2, name: '备用账号', session_name: 'backup', profile: null, cdp_port: null, enabled: true, priority: 2, login_status: 'logged_out' },
    ] } })
    mockRoute.query = { tab: 'xhs-accounts' }
    mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const text = document.body.textContent || ''
    expect(text, '绑定 profile 应展示').toContain('dapsmxcw')
    expect(text, '未绑定账号应显示占位文案').toContain('未绑定')
    expect(text, 'Profile 端口应展示').toContain('9223')
  })

  it('probes the bound profile chrome when clicking the cdp port', async () => {
    // 2026-11-10 行为变更：点击端口只做无副作用 CDP 探测，不拉起 Chrome 窗口
    const success = vi.spyOn(ElMessage, 'success')
    mocks.xhsAccounts = vi.fn().mockResolvedValue({ data: { data: [
      { id: 1, name: '主账号', session_name: 'main', profile: 'dapsmxcw', cdp_port: 9223, enabled: true, priority: 1, login_status: 'logged_in' },
    ] } })
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const portButton = wrapper.findAll('button').find((b) => b.text().includes('9223'))
    expect(portButton, 'Profile 端口应可点击').toBeTruthy()
    await portButton!.trigger('click')
    await flushPromises()

    expect(mocks.xhsAccountProfileProbe).toHaveBeenCalledWith(1)
    expect(mocks.openXhsAccountLogin).not.toHaveBeenCalled()
    expect(success).toHaveBeenCalledWith(expect.stringContaining('9223'))
  })

  it('warns instead of launching chrome when the profile instance is not running', async () => {
    const warning = vi.spyOn(ElMessage, 'warning')
    mocks.xhsAccountProfileProbe.mockResolvedValueOnce({ data: { data: { logged_in: false, reason: 'no_instance', cdp_port: 9223, blank_tabs: 0 } } })
    mocks.xhsAccounts = vi.fn().mockResolvedValue({ data: { data: [
      { id: 1, name: '主账号', session_name: 'main', profile: 'dapsmxcw', cdp_port: 9223, enabled: true, priority: 1, login_status: 'logged_out' },
    ] } })
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    const portButton = wrapper.findAll('button').find((b) => b.text().includes('9223'))
    await portButton!.trigger('click')
    await flushPromises()

    expect(mocks.openXhsAccountLogin).not.toHaveBeenCalled()
    expect(warning).toHaveBeenCalledWith(expect.stringContaining('9223'))
  })

  it('saves profile field when editing an account', async () => {
    const success = vi.spyOn(ElMessage, 'success')
    mocks.xhsAccounts = vi.fn().mockResolvedValue({ data: { data: [
      { id: 1, name: '主账号', session_name: 'main', profile: 'dapsmxcw', cdp_port: 9223, enabled: true, priority: 1, login_status: 'logged_in' },
    ] } })
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    await wrapper.findAll('button').find((b) => b.text().trim() === '编辑')!.trigger('click')
    await flushPromises()

    const inputs = document.body.querySelectorAll('input')
    let profileInput: HTMLInputElement | undefined
    for (const input of Array.from(inputs)) {
      const formItem = input.closest('.el-form-item')
      if (formItem?.textContent?.includes('Profile')) {
        profileInput = input as HTMLInputElement
        break
      }
    }
    expect(profileInput, '编辑对话框应有 Profile 输入框').toBeTruthy()
    profileInput!.value = 'u42bcdq6'
    profileInput!.dispatchEvent(new Event('input', { bubbles: true }))

    await wrapper.findAll('button').find((b) => b.text().trim() === '保存')!.trigger('click')
    await flushPromises()

    expect(mocks.updateXhsAccount).toHaveBeenCalled()
    const payload = mocks.updateXhsAccount.mock.calls[0][1] as Record<string, unknown>
    expect(payload.profile).toBe('u42bcdq6')
    expect(success).toHaveBeenCalledWith('保存成功')
  })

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
    expect(text, '编辑对话框应有 form-hint 提示').toContain('修改后旧 Chrome 实例会被释放')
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

  it('deletes an xhs account via api.deleteXhsAccount', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as any)
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    // 排除 toolbar 的「批量删除」按钮，只匹配行内「删除」按钮
    const deleteButton = wrapper.findAll('button').filter((b) => b.text().includes('删除') && !b.text().includes('批量'))[0]
    await deleteButton.trigger('click')
    await flushPromises()

    expect(mocks.deleteXhsAccount).toHaveBeenCalled()
  })

  it('keyword_groups_row_uses_cities_field_for_city_names', async () => {
    mockRoute.query = { tab: 'keyword-groups' }
    mocks.settings.mockImplementation((kind: string) => Promise.resolve({
      data: { data: kind === 'cities'
        ? [{ id: 1, code: 'nb', name: '宁波', enabled: true }]
        : [] },
    }))
    mocks.keywordGroups.mockResolvedValueOnce({
      data: { data: { items: [{
        id: 100, name: 'AI', description: '', enabled: true,
        city_codes: ['nb'],
        cities: [{ code: 'nb', name: '宁波' }],
        words: ['AI', 'agent'],
      }] } },
    })
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()
    // 表格应渲染 row.cities[].name 而非 row.city_codes 原 code
    expect(wrapper.text()).toContain('宁波')
  })

  it('keyword_groups_row_handles_missing_cities_field_without_crash', async () => {
    mockRoute.query = { tab: 'keyword-groups' }
    mocks.settings.mockImplementation(() => Promise.resolve({ data: { data: [] } }))
    mocks.keywordGroups.mockResolvedValueOnce({
      data: { data: { items: [{
        id: 101, name: '无字段', description: '', enabled: true,
        city_codes: [],
        // 故意没有 cities 字段：兼容旧 API
        words: ['x'],
      }] } },
    })
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()
    expect(wrapper.text()).toContain('未挂载')
  })

  // spec: docs/superpowers/specs/2026-08-22-settings-cities-preload-design.md
  // 回归:v0.7.0+4 之前 SettingsView 异步加载 cities 导致编辑关键词组时
  // "挂载城市"下拉弹层空、已挂 tag 显示 code 而非城市名。
  it('keyword_groups_edit_dialog_provides_cities_to_child_for_select_options', async () => {
    mockRoute.query = { tab: 'keyword-groups' }
    mocks.settings.mockImplementation((kind: string) => Promise.resolve({
      data: { data: kind === 'cities'
        ? [
            { id: 1, name: '宁波', code: 'city-cf9e0325', recent_filter: '一周内', enabled: true },
            { id: 2, name: '上海', code: 'city-99f1e469', recent_filter: '一周内', enabled: true },
            { id: 3, name: '杭州', code: 'city-c2d2d67e', recent_filter: '一周内', enabled: true },
          ]
        : [] },
    }))
    mocks.keywordGroups.mockResolvedValueOnce({
      data: { data: { items: [{
        id: 100, name: 'AI', description: '', enabled: true,
        city_codes: ['city-cf9e0325'],
        cities: [{ code: 'city-cf9e0325', name: '宁波' }],
        words: ['AI'],
      }] } },
    })
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()
    // 1) 进入页面就调过 cities(预加载逻辑生效)
    expect(mocks.settings.mock.calls.some((c) => c[0] === 'cities')).toBe(true)
    // 2) 点击编辑打开对话框
    const editButtons = wrapper.findAll('button').filter((b) => b.text().trim() === '编辑')
    expect(editButtons.length).toBeGreaterThan(0)
    await editButtons[0].trigger('click')
    await flushPromises()
    // 3) dialog body 里有"挂载城市"标签,已挂城市 tag 显示中文名"宁波"
    const dialogText = document.body.textContent || ''
    expect(dialogText).toContain('挂载城市')
    expect(dialogText).toContain('宁波')
    // 4) 关键:不应出现裸的 code 字符串作为 tag 内容
    // dialog 里的"挂载城市"section 内不应出现 `>city-cf9e0325<` 这种形式
    expect(dialogText).not.toMatch(/>\s*city-cf9e0325\s*</)
    // 5) "添加城市"下拉框存在
    expect(dialogText).toContain('添加城市')
  })

  it('keyword_groups_no_redundant_cities_api_call_after_first_load', async () => {
    // 切到非 cities tab 时,cities 已有数据不再重复拉
    mockRoute.query = { tab: 'keyword-groups' }
    mocks.settings.mockImplementation((kind: string) => Promise.resolve({
      data: { data: kind === 'cities'
        ? [{ id: 1, name: '宁波', code: 'nb', recent_filter: '一周内', enabled: true }]
        : [] },
    }))
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()
    // 初始 load 应只调 1 次 cities(预加载)
    const initialCitiesCalls = mocks.settings.mock.calls.filter((c) => c[0] === 'cities').length
    expect(initialCitiesCalls).toBe(1)
    // 触发一次列表重载(模拟后续操作),cities API 不应被再次调用
    await wrapper.vm.$nextTick()
    const afterCitiesCalls = mocks.settings.mock.calls.filter((c) => c[0] === 'cities').length
    expect(afterCitiesCalls).toBe(1) // 没重复
  })
})


describe('SettingsView - not_started 登录状态语义', () => {
  it('shows Chrome 未运行 (not raw not_started) for login_status=not_started', async () => {
    mocks.xhsAccounts.mockResolvedValue({ data: { data: [
      { id: 5, name: '离线号', remark: '', session_name: 'xhs-off', enabled: true, priority: 1, login_status: 'not_started' },
    ] } })
    mockRoute.query = { tab: 'xhs-accounts' }
    const wrapper = mount(SettingsView, { attachTo: document.body, global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(wrapper.text()).toContain('Chrome 未运行')
    expect(wrapper.text()).not.toContain('not_started')
  })
})
