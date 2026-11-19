<script setup lang="ts">
import { Delete, Download, Edit, MagicStick, Plus, QuestionFilled, UploadFilled } from '@element-plus/icons-vue'
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { useRoute } from 'vue-router'
import { api } from '@/api/client'
import { usePagination } from '@/composables/usePagination'
import { confirmSafe } from '@/utils/confirm'
import KeywordGroupSettings from '@/components/KeywordGroupSettings.vue'
import BloggerGroupSettings from '@/components/BloggerGroupSettings.vue'

const route = useRoute()
const tab = ref<'cities' | 'bloggers' | 'keyword-groups' | 'blogger-groups' | 'xhs-accounts' | 'system-config'>(
  (route.query.tab as any) || 'cities',
)
watch(() => route.query.tab, (newTab) => {
  if (newTab) {
    tab.value = newTab as any
    load()
  }
})
const systemConfig = ref<Record<string, any>>({})
const systemConfigLoading = ref(false)
const systemConfigSaving = ref(false)
const rows = ref<any[]>([])
const cities = ref<any[]>([])
// 配置中心各表格前端分页（admin/audit-logs 走后端真分页）
const {
  page: rowsPage,
  size: rowsSize,
  sizeOptions: rowsSizeOptions,
  total: rowsTotal,
  pagedRows,
  onSizeChange: onRowsSizeChange,
  onPageChange: onRowsPageChange,
} = usePagination(() => rows.value, { defaultSize: 20 })
const dialog = ref(false)
const editingId = ref<number | null>(null)
const enrichingId = ref<number | null>(null)
const importingBloggers = ref(false)
const checkingEnvId = ref<number | null>(null)
const openingLoginId = ref<number | null>(null)
// 5 个 tab 各自独立的 selection；切换 tab 时不会残留。
const citiesSelectedIds = ref<number[]>([])
const bloggersSelectedIds = ref<number[]>([])
const xhsAccountsSelectedIds = ref<number[]>([])
const form = reactive<any>({})
const recentFilters = ['不限', '一天内', '一周内', '半年内']

const loginStatusMeta: Record<string, { type: string; label: string }> = {
  logged_in: { type: 'success', label: '已登录' },
  logged_out: { type: 'danger', label: '未登录' },
  not_started: { type: 'warning', label: 'Chrome 未运行' },
  unknown: { type: 'info', label: '未知' },
}
const loginStatusOf = (status: string) => loginStatusMeta[status] || { type: 'info', label: status || '未知' }

async function load() {
  try {
    if (tab.value === 'system-config') {
      await loadSystemConfig()
      return
    }
    if (tab.value === 'keyword-groups' || tab.value === 'blogger-groups') {
      // 子组件 (KeywordGroupSettings / BloggerGroupSettings) 各自 onMounted 时
      // 自己调 api.keywordGroups / api.bloggerGroups 拉 rows。这里只负责预加载 cities
      // 给子组件编辑对话框的"挂载城市"下拉用。
      // spec: docs/superpowers/specs/2026-08-22-settings-cities-preload-design.md
      if (cities.value.length === 0) {
        try {
          cities.value = (await api.settings('cities')).data.data || []
        } catch {
          cities.value = []
        }
      }
      return
    }
    if (tab.value === 'xhs-accounts') {
      try {
        rows.value = (await api.xhsAccounts()).data.data || []
      } catch {
        rows.value = []
      }
      return
    }
    try {
      rows.value = (await api.settings(tab.value)).data.data || []
    } catch {
      rows.value = []
    }
    if (tab.value === 'cities') {
      cities.value = rows.value
    } else if (cities.value.length === 0) {
      // 博主列表(tab=bloggers)表格也用 cities.find() 渲染城市 tag
      // spec: docs/superpowers/specs/2026-08-22-settings-cities-preload-design.md
      try {
        cities.value = (await api.settings('cities')).data.data || []
      } catch {
        cities.value = []
      }
    }
  } catch {
    // 顶层兜底，防止异常阻断 tab 切换
  }
}

function resetForm() {
  Object.keys(form).forEach((key) => delete form[key])
  if (tab.value === 'cities') Object.assign(form, { name: '', recent_filter: '一周内', enabled: true })
  else if (tab.value === 'xhs-accounts') Object.assign(form, { name: '', remark: '', profile: '', platform_user_id: '', cdp_port: null, enabled: true, priority: 0, platform: 'xhs' })
  else Object.assign(form, { platform_user_id: '', username: '', profile_url: '', city_codes: [], enabled: true, max_notes_per_crawl: 0 })
}

function open(row?: any) {
  editingId.value = row?.id ?? null
  resetForm()
  if (row) Object.assign(form, row)
  dialog.value = true
}

async function save() {
  if (tab.value === 'cities' && !form.name?.trim()) {
    ElMessage.warning('请填写城市名称')
    return
  }
  if (tab.value === 'xhs-accounts') {
    if (!form.name?.trim()) {
      ElMessage.warning('请填写账号名称')
      return
    }
    if (editingId.value) await api.updateXhsAccount(editingId.value, form)
    else await api.createXhsAccount(form)
    dialog.value = false
    ElMessage.success('保存成功')
    await load()
    return
  }
  if (editingId.value) await api.updateSetting(tab.value, editingId.value, form)
  else await api.createSetting(tab.value, form)
  dialog.value = false
  ElMessage.success('保存成功')
  await load()
}

async function remove(row: any) {
  if (!await confirmSafe(`确认删除“${row.name || row.username}”？`, '删除确认', { type: 'warning' })) return
  if (tab.value === 'xhs-accounts') {
    await api.deleteXhsAccount(row.id)
  } else {
    await api.deleteSetting(tab.value, row.id)
  }
  ElMessage.success('已删除')
  await load()
}

async function batchRemove() {
  // 根据当前 tab 选择对应的 selectedIds 与 API
  const ids =
    tab.value === 'cities' ? citiesSelectedIds.value :
    tab.value === 'bloggers' ? bloggersSelectedIds.value :
    tab.value === 'xhs-accounts' ? xhsAccountsSelectedIds.value :
    []
  if (ids.length === 0) return
  if (!await confirmSafe(
    `确认批量删除选中的 ${ids.length} 项？此操作不可撤销。`,
    '批量删除',
    { type: 'warning' },
  )) return
  try {
    if (tab.value === 'cities') await api.batchDeleteCities(ids)
    else if (tab.value === 'bloggers') await api.batchDeleteBloggers(ids)
    else if (tab.value === 'xhs-accounts') await api.batchDeleteXhsAccounts(ids)
    ElMessage.success(`已批量删除 ${ids.length} 项`)
    // 清空 selection + reload
    if (tab.value === 'cities') citiesSelectedIds.value = []
    else if (tab.value === 'bloggers') bloggersSelectedIds.value = []
    else if (tab.value === 'xhs-accounts') xhsAccountsSelectedIds.value = []
    await load()
  } catch (error: any) {
    const reason = error.response?.data?.message || error.response?.data?.detail || '批量删除失败'
    ElMessage.error(reason)
  }
}

function mergeRowData(row: any, data: any) {
  const idx = rows.value.findIndex((r) => r.id === row.id)
  if (idx !== -1) rows.value[idx] = { ...rows.value[idx], ...data }
}

// 打开后自动检测闭环（画布块1.4/2.2）：每 5s 探测一次，最多 24 次。
// 每次响应都合并回行数据——登录状态、profile 自动建档回填、platform_user_id 随 _dump 返回。
async function pollLoginStatus(row: any, maxAttempts = 24) {
  for (let i = 0; i < maxAttempts; i++) {
    try {
      const res = await api.checkXhsAccountLogin(row.id)
      const data = res.data.data || {}
      mergeRowData(row, data)
      if (data.logged_in) {
        ElMessage.success(`「${row.name}」已登录${data.platform_user_id ? `（ID ${data.platform_user_id}）` : ''}`)
        return
      }
    } catch {
      // 单次探测失败（Chrome 刚启动/扩展未就绪）继续下一轮
    }
    await new Promise((r) => setTimeout(r, 5000))
  }
  ElMessage.warning(`「${row.name}」未检测到登录，请在该窗口完成扫码，稍后点「检测环境」确认`)
}

async function openProfilePort(row: any) {
  // 2026-11-10：点击端口只做**无副作用探测**（纯 CDP 只读），不再拉起 Chrome 窗口。
  // 原实现调 openXhsAccountLogin（复用 open-login 链路）→ adapter.check_login(foreground=True)
  // → 拉前台 + 在 about:blank 上 eval 失败后再开新 tab（「保留不关」）
  // → 用户看到一堆多余空白页，且每次点击都多一个。
  // 现在：先探测（零副作用）；只有 Chrome 没运行时才提示需要「扫码登录」启动实例。
  openingLoginId.value = row.id
  try {
    const res = await api.xhsAccountProfileProbe(row.id)
    const data = res.data.data || {}
    const port = data.cdp_port ?? row.cdp_port
    if (data.reason === 'no_instance') {
      ElMessage.warning(`「${row.name}」的 Chrome 未运行（端口 ${port}），请点「扫码登录」启动`)
      await load()
      return
    }
    if (data.logged_in) {
      ElMessage.success(`「${row.name}」已登录（端口 ${port}）`)
    } else {
      ElMessage.warning(`「${row.name}」未检测到登录（端口 ${port}），可在该窗口扫码后点「检测环境」`)
    }
    // 顺带清理探测遗留的空白页
    if ((data.blank_tabs || 0) > 0) {
      try {
        await api.cleanupXhsAccountBlankTabs(row.id)
      } catch {
        /* 清理失败不打扰用户 */
      }
    }
    await load()
  } catch (error: any) {
    const reason =
      error.response?.data?.message ||
      error.response?.data?.detail ||
      '探测 profile 失败'
    ElMessage.error(reason)
  } finally {
    openingLoginId.value = null
  }
}

async function openLogin(row: any) {
  // 打开该账号的独立 Chrome 实例到前台，让你扫码登录。
  // cookie 写入该账号的 user-data-dir，下次抓取直接复用，不会串号。
  openingLoginId.value = row.id
  try {
    const res = await api.openXhsAccountLogin(row.id)
    const port = res.data.data?.port ?? row.cdp_port
    ElMessage.success(`「${row.name}」Chrome 已打开（端口 ${port}），请在该窗口完成扫码登录`)
    await load()
    await pollLoginStatus(row)
  } catch (error: any) {
    const reason =
      error.response?.data?.message ||
      error.response?.data?.detail ||
      '打开登录页失败'
    ElMessage.error(reason)
  } finally {
    openingLoginId.value = null
  }
}

async function checkExtensionEnv(row: any) {
  checkingEnvId.value = row.id
  try {
    const res = await api.xhsAccountExtensionStatus(row.id)
    const d = res.data.data || {}
    // 合并回列表：未绑定 profile 时后端已自动建档回填（画布块3.3）
    mergeRowData(row, d)
    const parts = [
      d.chrome_running ? 'Chrome 运行中' : 'Chrome 未运行',
      d.extension_installed ? '扩展已加载' : '扩展未加载',
      `opencli 插件${d.profile_connected ? '已连接' : '未连接'}`,
    ]
    if (d.chrome_running && d.extension_installed && d.profile_connected) {
      ElMessage.success(`「${row.name}」${parts.join('，')}（端口 ${d.cdp_port}）`)
    } else {
      ElMessage.warning(`「${row.name}」${parts.join('，')}。可点「扫码登录」重新打开实例`)
    }
  } catch (error: any) {
    const reason = error.response?.data?.message || error.response?.data?.detail || '检测环境失败'
    ElMessage.error(reason)
  } finally {
    checkingEnvId.value = null
  }
}

async function enrich(row: any) {
  enrichingId.value = row.id
  try {
    await api.enrichBlogger(row.id)
    ElMessage.success(`已补充 ${row.username} 的主页与用户 ID`)
    await load()
  } catch (error: any) {
    const reason = error.response?.data?.message || error.response?.data?.detail
    ElMessage.error(reason || '补充博主信息失败')
  } finally {
    enrichingId.value = null
  }
}

async function downloadTemplate() {
  const response = await api.downloadBloggerTemplate()
  const url = URL.createObjectURL(response.data)
  const link = document.createElement('a')
  link.href = url
  link.download = 'blogger-import-template.xlsx'
  link.click()
  URL.revokeObjectURL(url)
}

async function importFile(uploadFile: any) {
  if (!uploadFile.raw) return
  importingBloggers.value = true
  try {
    const response = await api.importBloggers(uploadFile.raw)
    const result = response.data.data
    ElMessage.success(`导入成功：新增 ${result.created}，更新 ${result.updated}`)
    await load()
  } catch (error: any) {
    ElMessage.error(error.response?.data?.message || error.response?.data?.detail || '批量导入失败')
  } finally {
    importingBloggers.value = false
  }
}

async function loadSystemConfig() {
  systemConfigLoading.value = true
  try {
    const res = await api.systemConfig()
    systemConfig.value = res.data.data || {}
  } catch (error: any) {
    ElMessage.error(error.response?.data?.message || '加载系统配置失败')
  } finally {
    systemConfigLoading.value = false
  }
}

async function saveSystemConfig() {
  systemConfigSaving.value = true
  try {
    await api.updateSystemConfig(systemConfig.value)
    ElMessage.success('系统配置已保存，重启服务后生效')
    await loadSystemConfig()
  } catch (error: any) {
    ElMessage.error(error.response?.data?.message || '保存系统配置失败')
  } finally {
    systemConfigSaving.value = false
  }
}

onMounted(load)
</script>

<template>
  <ElCard shadow="never" class="page-card">
    <div class="toolbar">
      <ElButton v-if="tab === 'cities' || tab === 'bloggers'" type="primary" :icon="Plus" @click="open()">{{ tab === 'cities' ? '新增城市' : '新增博主' }}</ElButton>
      <ElButton v-if="tab === 'xhs-accounts'" type="primary" :icon="Plus" @click="open()">新增账号</ElButton>
      <ElButton v-if="tab === 'bloggers'" :icon="Download" @click="downloadTemplate">下载模板</ElButton>
      <ElUpload v-if="tab === 'bloggers'" :show-file-list="false" :auto-upload="false" accept=".xlsx,.csv" :on-change="importFile">
        <ElButton :icon="UploadFilled" :loading="importingBloggers">批量导入</ElButton>
      </ElUpload>
      <ElButton
        v-if="tab === 'cities' || tab === 'bloggers' || tab === 'xhs-accounts'"
        type="danger"
        :disabled="(tab === 'cities' ? citiesSelectedIds : tab === 'bloggers' ? bloggersSelectedIds : xhsAccountsSelectedIds).length === 0"
        @click="batchRemove"
      >
        批量删除 ({{ tab === 'cities' ? citiesSelectedIds.length : tab === 'bloggers' ? bloggersSelectedIds.length : xhsAccountsSelectedIds.length }})
      </ElButton>
    </div>

    <ElCard v-if="tab === 'cities'" shadow="never" class="config-card">
      <template #header>城市配置 <span class="config-hint">配置抓取目标城市与时间范围</span></template>
      <ElTable :data="pagedRows" @selection-change="(rows: any[]) => (citiesSelectedIds = rows.map((r: any) => r.id))">
        <ElTableColumn type="selection" width="50" />
        <ElTableColumn prop="name" label="城市" min-width="140" />
        <ElTableColumn prop="recent_filter" label="抓取时间范围" width="150" />
        <ElTableColumn label="状态" width="100"><template #default="scope"><ElTag :type="scope.row.enabled ? 'success' : 'info'">{{ scope.row.enabled ? '已启用' : '已停用' }}</ElTag></template></ElTableColumn>
        <ElTableColumn label="操作" min-width="200" class-name="action-column">
          <template #default="scope">
            <ElButton text type="primary" :icon="Edit" @click="open(scope.row)">编辑</ElButton>
            <ElButton text type="danger" :icon="Delete" @click="remove(scope.row)">删除</ElButton>
          </template>
        </ElTableColumn>
      </ElTable>
      <ElPagination
        v-if="rowsTotal > 0"
        class="pagination-bar"
        :page-size="rowsSize"
        :current-page="rowsPage"
        :page-sizes="rowsSizeOptions"
        :total="rowsTotal"
        layout="total, sizes, prev, pager, next, jumper"
        @size-change="onRowsSizeChange"
        @current-change="onRowsPageChange"
      />
    </ElCard>

    <ElTable v-else-if="tab === 'bloggers'" :data="pagedRows" @selection-change="(rows: any[]) => (bloggersSelectedIds = rows.map((r: any) => r.id))">
      <ElTableColumn type="selection" width="50" />
      <ElTableColumn prop="username" label="博主" />
      <ElTableColumn prop="profile_url" label="主页" min-width="280" show-overflow-tooltip />
      <ElTableColumn label="城市" min-width="200"><template #default="scope">
        <template v-if="(scope.row.city_codes || []).length">
          <ElTag v-for="code in scope.row.city_codes" :key="code" class="keyword-tag">{{ cities.find((city) => city.code === code)?.name || code }}</ElTag>
        </template>
        <span v-else>未关联</span>
      </template></ElTableColumn>
      <ElTableColumn label="状态" width="100"><template #default="scope"><ElTag :type="scope.row.enabled ? 'success' : 'info'">{{ scope.row.enabled ? '已启用' : '已停用' }}</ElTag></template></ElTableColumn>
      <ElTableColumn label="抓取上限" width="120"><template #default="scope">{{ scope.row.max_notes_per_crawl ? scope.row.max_notes_per_crawl + ' 篇' : '不限制' }}</template></ElTableColumn>
      <ElTableColumn label="操作" min-width="280" class-name="action-column"><template #default="scope">
        <ElButton v-if="!scope.row.profile_url" text type="warning" :icon="MagicStick" :loading="enrichingId === scope.row.id" @click="enrich(scope.row)">补充博主信息</ElButton>
        <ElButton text type="primary" :icon="Edit" @click="open(scope.row)">编辑</ElButton>
        <ElButton text type="danger" :icon="Delete" @click="remove(scope.row)">删除</ElButton>
      </template></ElTableColumn>
    </ElTable>
    <ElPagination
      v-if="tab === 'bloggers' && rowsTotal > 0"
      class="pagination-bar"
      :page-size="rowsSize"
      :current-page="rowsPage"
      :page-sizes="rowsSizeOptions"
      :total="rowsTotal"
      layout="total, sizes, prev, pager, next, jumper"
      @size-change="onRowsSizeChange"
      @current-change="onRowsPageChange"
    />

    <ElCard v-if="tab === 'xhs-accounts'" shadow="never" class="config-card">
      <template #header>采集账号配置 <span class="config-hint">每个账号独立 Chrome 实例 + 独立 Cookie（小红书走 API 优先通道，抖音走 opencli douyin）</span></template>
      <ElTable :data="pagedRows" @selection-change="(rows: any[]) => (xhsAccountsSelectedIds = rows.map((r: any) => r.id))">
        <ElTableColumn type="selection" width="50" />
        <ElTableColumn prop="name" label="账号名称" min-width="140" />
        <ElTableColumn prop="platform" label="平台" width="90">
          <template #default="scope">
            <ElTag :type="scope.row.platform === 'douyin' ? 'warning' : 'success'">
              {{ scope.row.platform === 'douyin' ? '抖音' : '小红书' }}
            </ElTag>
          </template>
        </ElTableColumn>
        <ElTableColumn prop="platform_user_id" label="平台账号 ID" min-width="180" show-overflow-tooltip>
          <template #default="scope">
            <span v-if="scope.row.platform_user_id">{{ scope.row.platform_user_id }}</span>
            <span v-else style="color: #909399">扫码后自动读取</span>
          </template>
        </ElTableColumn>
        <ElTableColumn prop="remark" label="备注" min-width="120" show-overflow-tooltip />
        <ElTableColumn prop="session_name" label="Session 名" min-width="140" />
        <ElTableColumn label="Profile" min-width="130">
          <template #default="scope">
            <span v-if="scope.row.profile">{{ scope.row.profile }}</span>
            <span v-else style="color: #909399">未绑定</span>
          </template>
        </ElTableColumn>
        <ElTableColumn label="Profile 端口" width="110">
          <template #default="scope">
            <ElButton v-if="scope.row.cdp_port" text type="primary" @click="openProfilePort(scope.row)">{{ scope.row.cdp_port }}</ElButton>
            <span v-else style="color: #909399">—</span>
          </template>
        </ElTableColumn>
        <ElTableColumn label="登录状态" width="120">
          <template #default="scope">
            <ElTag :type="loginStatusOf(scope.row.login_status).type as any">{{ loginStatusOf(scope.row.login_status).label }}</ElTag>
          </template>
        </ElTableColumn>
      <ElTableColumn label="启用" width="90">
        <template #default="scope">
          <ElTag :type="scope.row.enabled ? 'success' : 'info'">{{ scope.row.enabled ? '已启用' : '已停用' }}</ElTag>
        </template>
      </ElTableColumn>
      <ElTableColumn prop="priority" label="优先级" width="90" />
      <ElTableColumn label="操作" min-width="360" class-name="action-column">
        <template #default="scope">
          <ElButton text type="primary" :loading="openingLoginId === scope.row.id" @click="openLogin(scope.row)">扫码登录</ElButton>
          <ElButton text type="primary" :loading="checkingEnvId === scope.row.id" @click="checkExtensionEnv(scope.row)">检测环境</ElButton>
          <ElButton text type="primary" :icon="Edit" @click="open(scope.row)">编辑</ElButton>
          <ElButton text type="danger" :icon="Delete" @click="remove(scope.row)">删除</ElButton>
        </template>
      </ElTableColumn>
      </ElTable>
      <ElPagination
        v-if="rowsTotal > 0"
        class="pagination-bar"
        :page-size="rowsSize"
        :current-page="rowsPage"
        :page-sizes="rowsSizeOptions"
        :total="rowsTotal"
        layout="total, sizes, prev, pager, next, jumper"
        @size-change="onRowsSizeChange"
        @current-change="onRowsPageChange"
      />
    </ElCard>

    <KeywordGroupSettings v-if="tab === 'keyword-groups'" :cities="cities" />

    <BloggerGroupSettings v-if="tab === 'blogger-groups'" />

    <ElCard v-if="tab === 'system-config'" v-loading="systemConfigLoading" shadow="never" class="config-card">
      <template #header>系统配置 <span class="config-hint">修改后需重启服务生效</span></template>

      <ElForm label-width="180px" label-position="left">
        <div class="config-group">
          <h4 class="config-group-title">活动识别模型</h4>
          <ElFormItem label="API Key">
            <ElInput v-model="systemConfig.minimax_api_key" type="password" show-password placeholder="MiniMax API 密钥" />
          </ElFormItem>
          <ElFormItem label="API 地址">
            <ElInput v-model="systemConfig.minimax_base_url" placeholder="https://api.minimaxi.com/v1" />
          </ElFormItem>
          <ElFormItem label="模型名称">
            <ElInput v-model="systemConfig.minimax_model" placeholder="MiniMax-M3" />
          </ElFormItem>
          <ElFormItem label="超时时间（秒）">
            <ElInputNumber v-model="systemConfig.minimax_timeout_seconds" :min="10" :step="30" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="并发调用数">
            <ElInputNumber v-model="systemConfig.minimax_concurrency" :min="1" :max="4" :step="1" style="width: 100%" />
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">采集通道</h4>
          <ElFormItem label="API 优先抓取">
            <ElSwitch v-model="systemConfig.api_first_enabled" />
            <span class="form-hint">开启后搜索/详情/博主笔记优先走小红书内部 API（快 20 倍以上，数据结构化）；API 失效（登录态过期/签名失败/限流）时自动回退浏览器通道。关闭则完全走浏览器通道（旧行为）。</span>
          </ElFormItem>
          <ElFormItem label="图片下载通道">
            <ElSelect v-model="systemConfig.image_download_channel" style="width: 100%">
              <ElOption label="跟随适配器（API 优先，失败回退浏览器）" value="adapter" />
              <ElOption label="强制浏览器通道（opencli）" value="opencli" />
            </ElSelect>
            <span class="form-hint">API 通道图片来自详情接口直链；浏览器通道走 opencli download。一般保持默认即可。</span>
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">抖音采集</h4>
          <ElFormItem label="浏览器命令超时（秒）">
            <ElInputNumber v-model="systemConfig.douyin_browser_command_timeout" :min="30" :max="600" :step="30" style="width: 100%" />
            <span class="form-hint">抖音页面 JS 渲染慢，默认 30 秒会报「did not render result cards」，建议 ≥120 秒。</span>
          </ElFormItem>
          <ElFormItem label="抖音 sec_uid">
            <ElInput v-model="systemConfig.douyin_sec_uid" placeholder="抖音用户主页 ID 尾段（MS4wLjABAAAA...），用于抓取博主视频列表" />
            <span class="form-hint">留空时用当前登录账号的主页。抖音博主主页 URL 里的最后一段即是。</span>
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">抓取并发配置</h4>
          <ElFormItem label="OCR 并行进程数">
            <ElInputNumber v-model="systemConfig.ocr_parallel_workers" :min="1" :max="8" :step="1" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="LLM 并行线程数">
            <ElInputNumber v-model="systemConfig.llm_parallel_workers" :min="1" :max="16" :step="1" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="下载批大小">
            <ElInputNumber v-model="systemConfig.download_batch_size" :min="1" :max="20" :step="1" style="width: 100%" />
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">PaddleOCR</h4>
          <ElFormItem label="启用 OCR">
            <ElSwitch v-model="systemConfig.ocr_enabled" />
          </ElFormItem>
          <ElFormItem label="识别语言">
            <ElSelect v-model="systemConfig.ocr_language" style="width: 100%">
              <ElOption label="中英文 (ch)" value="ch" />
              <ElOption label="英文 (en)" value="en" />
            </ElSelect>
          </ElFormItem>
          <ElFormItem label="最低置信度">
            <ElInputNumber v-model="systemConfig.ocr_min_confidence" :min="0" :max="1" :step="0.1" :precision="1" style="width: 100%" />
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">单笔记流水线重试</h4>
          <ElFormItem label="最大重试次数">
            <ElInputNumber v-model="systemConfig.pipeline_stage_max_retries" :min="1" :max="10" :step="1" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="重试间隔（秒）">
            <ElInputNumber v-model="systemConfig.pipeline_stage_retry_delay_seconds" :min="0.5" :max="60" :step="0.5" :precision="1" style="width: 100%" />
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">小红书滚动策略</h4>
          <ElFormItem label="目标笔记数">
            <ElInputNumber v-model="systemConfig.xhs_search_target_count" :min="10" :max="200" :step="10" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="最大滚动轮数">
            <ElInputNumber v-model="systemConfig.xhs_search_scroll_max_rounds" :min="1" :max="30" :step="1" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="滚动像素">
            <ElInputNumber v-model="systemConfig.xhs_scroll_pixels" :min="200" :max="2000" :step="100" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="停滞轮数阈值">
            <ElInputNumber v-model="systemConfig.xhs_scroll_stagnant_rounds" :min="1" :max="10" :step="1" style="width: 100%" />
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">定时任务熔断（全局）</h4>
          <ElFormItem label="连续失败阈值（次）">
            <ElInputNumber
              v-model="systemConfig.schedule_consecutive_fail_limit"
              :min="1"
              :max="50"
              :step="1"
              style="width: 100%"
            />
            <span class="form-hint">同一 schedule 连续 N 次失败后进入冷却。覆盖默认值；schedule 单条为空则用全局。</span>
          </ElFormItem>
          <ElFormItem label="冷却重启间隔（分钟）">
            <ElInputNumber
              v-model="systemConfig.schedule_retry_interval_minutes"
              :min="1"
              :max="1440"
              :step="5"
              style="width: 100%"
            />
            <span class="form-hint">冷却到期后自动重启一次抓取；覆盖默认值。</span>
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">抓取工具</h4>
          <ElFormItem label="opencli 路径">
            <ElInput
              v-model="systemConfig.opencli_bin"
              placeholder="opencli"
              clearable
            >
              <template #append>
                <ElTooltip content="支持绝对路径，留空回退 PATH 解析" placement="top">
                  <ElIcon><QuestionFilled /></ElIcon>
                </ElTooltip>
              </template>
            </ElInput>
          </ElFormItem>
          <ElFormItem label="Chrome 路径">
            <ElInput v-model="systemConfig.chrome_bin" placeholder="google-chrome / /Applications/Google Chrome.app/.../Google Chrome" />
          </ElFormItem>
          <ElFormItem label="Chrome user-data 目录">
            <ElInput v-model="systemConfig.chrome_user_data_dir" placeholder="./data/chrome-pool" />
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">多账号轮询</h4>
          <ElFormItem label="每 N 篇切账号">
            <ElInputNumber
              v-model="systemConfig.account_rotation_notes"
              :min="0"
              :max="1000"
              :step="5"
              style="width: 100%"
            />
            <span class="form-hint">每个账号连续抓 N 篇后主动切换到下一个账号（避免触发频率限制）。0 = 关闭主动轮询，仅失败切换。仅当 ≥2 个账号都配置了 CDP 时生效。</span>
          </ElFormItem>
        </div>

        <div class="config-group">
          <h4 class="config-group-title">抓取数量</h4>
          <ElFormItem label="单次搜索上限">
            <ElInputNumber v-model="systemConfig.search_limit" :min="10" :max="500" :step="10" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="每周搜索上限">
            <ElInputNumber v-model="systemConfig.weekly_search_limit" :min="0" :max="5000" :step="50" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="连续失败熔断阈值">
            <ElInputNumber v-model="systemConfig.consecutive_note_failure_limit" :min="1" :max="20" :step="1" style="width: 100%" />
          </ElFormItem>
          <ElFormItem label="活动有效窗口（天）">
            <ElInputNumber v-model="systemConfig.activity_future_window_days" :min="7" :max="365" :step="7" style="width: 100%" />
          </ElFormItem>
        </div>

        <ElFormItem>
          <ElButton type="primary" :loading="systemConfigSaving" @click="saveSystemConfig">保存配置</ElButton>
          <ElButton @click="loadSystemConfig">重置</ElButton>
        </ElFormItem>
      </ElForm>
    </ElCard>
  </ElCard>

  <ElDialog v-model="dialog" :title="`${editingId ? '编辑' : '新增'}${tab === 'cities' ? '城市' : tab === 'xhs-accounts' ? '账号' : '博主'}`" width="620">
    <ElForm label-width="110px">
      <template v-if="tab === 'cities'">
        <ElFormItem label="城市名称"><ElInput v-model="form.name" placeholder="例如：宁波" /></ElFormItem>
        <ElFormItem label="抓取时间范围"><ElSelect v-model="form.recent_filter" style="width: 100%"><ElOption v-for="item in recentFilters" :key="item" :label="item" :value="item" /></ElSelect></ElFormItem>
        <ElFormItem label="启用"><ElSwitch v-model="form.enabled" /></ElFormItem>
      </template>
      <template v-else-if="tab === 'xhs-accounts'">
        <ElFormItem label="采集平台">
          <ElSelect v-model="form.platform" style="width: 100%">
            <ElOption label="小红书" value="xhs" />
            <ElOption label="抖音" value="douyin" />
          </ElSelect>
          <div class="form-hint">抖音账号走 opencli douyin 命令族；小红书账号走 API 优先通道。账号登录态各自独立。</div>
        </ElFormItem>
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
          title="新增后请点击该行的「扫码登录」拉起浏览器，扫码后自动检测登录状态"
          description="系统会自动按账号名称生成唯一的 Session 名（xhs-<账号名>，重名追加 -2/-3），无需手动填写。"
        />
      </template>
      <template v-else>
        <ElFormItem label="小红书用户 ID"><ElInput v-model="form.platform_user_id" placeholder="可选；留空后续可补" /></ElFormItem>
        <ElFormItem label="博主名称"><ElInput v-model="form.username" /></ElFormItem>
        <ElFormItem label="主页地址"><ElInput v-model="form.profile_url" placeholder="可选；后续可补" /></ElFormItem>
        <ElFormItem label="关联城市">
          <ElSelect v-model="form.city_codes" multiple collapse-tags collapse-tags-tooltip placeholder="选择 1 个或多个城市" style="width: 100%">
            <ElOption v-for="city in cities" :key="city.code" :label="city.name" :value="city.code" />
          </ElSelect>
        </ElFormItem>
        <ElFormItem label="启用"><ElSwitch v-model="form.enabled" /></ElFormItem>
        <ElFormItem label="抓取上限"><ElInputNumber v-model="form.max_notes_per_crawl" :min="0" :step="5" placeholder="0 表示不限制" style="width: 100%" /></ElFormItem>
      </template>
    </ElForm>
    <template #footer><ElButton @click="dialog = false">取消</ElButton><ElButton type="primary" @click="save">保存</ElButton></template>
  </ElDialog>
</template>

<style scoped>
.keyword-tag { margin: 3px 6px 3px 0; }
.config-card { margin-top: 16px; }
.config-hint { font-size: 13px; color: #909399; font-weight: normal; margin-left: 8px; }
.config-group { margin-bottom: 8px; }
.config-group-title { font-size: 15px; font-weight: 600; color: #303133; margin: 0 0 12px 0; padding-bottom: 8px; border-bottom: 1px solid #ebeef5; }
.form-hint { font-size: 12px; color: #909399; margin-top: 4px; line-height: 1.5; }
</style>
