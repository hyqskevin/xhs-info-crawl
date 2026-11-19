/** 判断当前是否在登录页（hash 路由模式）。 */
export function isLoginPage(): boolean {
  return location.hash === '#/login'
}

/** 跳转到登录页（hash 路由模式）。 */
export function goLogin(): void {
  location.hash = '#/login'
}

/**
 * 401 强制登出标记。
 *
 * 关联 bug（2026-11-12 实测复现）：token 过期后 401 拦截器同步删 localStorage +
 * goLogin()，但 pinia store 的 clear() 是异步动态 import，晚于 router.beforeEach
 * 执行。守卫读到 store.token 仍是旧值 → isAuthenticated=true → 把 /login 强制
 * 重定向回 /dashboard → 轮询再 401 → 无限拉锯，登录页永远渲染不出来
 * （实测 30s 内 51 次跳 login 被 20 次踢回）。
 *
 * 修复：401 时同步写此标记；守卫见标记即放行去 /login 且不再回踢。
 * 正常登录成功后清除标记。
 */
let forceLogoutAt: number | null = null

/** 401 拦截器调用：标记「这次跳登录是被迫的」，豁免守卫的已登录回踢。 */
export function markForceLogout(): void {
  forceLogoutAt = Date.now()
}

/** 守卫调用：forceLogout 标记是否仍然有效（5s 窗口内）。 */
export function isForceLogoutActive(): boolean {
  if (forceLogoutAt === null) return false
  if (Date.now() - forceLogoutAt > 5000) {
    forceLogoutAt = null
    return false
  }
  return true
}

/** 登录成功后清除标记，恢复守卫的正常回踢行为。 */
export function clearForceLogout(): void {
  forceLogoutAt = null
}

/**
 * 401 熔断器（auth 401 breaker）。
 *
 * 背景（2026-11-12 一级故障）：JWT 过期后仪表盘 3s 轮询 + 各视图初始化请求
 * 持续真打后端，3.5h 累计 8000+ 条 401（HTTP 401 Storm）。跳转拉锯已由
 * forceLogout 标记修复，但轮询与跳转竞态窗口内的 in-flight 请求仍会逐个
 * 打到后端吃 401 —— 必须在前端熔断：连续 2 次 401 后短路所有请求（登录
 * 接口豁免），后端流量归零，直至重新登录成功。
 *
 * 阈值可配置（优先级从高到低）：
 * 1. window.__APP_CONFIG__.auth401BreakerThreshold（launcher 注入，运行时改 .env 生效）
 * 2. import.meta.env.VITE_AUTH_401_BREAKER_THRESHOLD（构建期）
 * 3. 默认 2
 *
 * 计数语义：连续 N 次 401（任何一次成功响应都会清零）。登录接口自身的
 * 401（= 用户名或密码错误）不计入，否则连错两次密码会锁死正确密码。
 */
const AUTH_401_BREAKER_DEFAULT_THRESHOLD = 2

function resolveAuth401BreakerThreshold(): number {
  const runtime = (window as unknown as {
    __APP_CONFIG__?: { auth401BreakerThreshold?: unknown }
  }).__APP_CONFIG__
  const raw = runtime?.auth401BreakerThreshold ?? import.meta.env.VITE_AUTH_401_BREAKER_THRESHOLD
  const parsed = Number(raw)
  if (Number.isFinite(parsed) && parsed >= 1) return Math.floor(parsed)
  return AUTH_401_BREAKER_DEFAULT_THRESHOLD
}

let auth401BreakerOpen = false
let auth401ConsecutiveCount = 0

/**
 * 请求拦截器调用：熔断打开时返回 true，调用方应直接短路请求（不发网络）。
 * 登录接口豁免——登录页必须在熔断状态下仍能提交凭据。
 */
export function isAuth401BreakerOpen(url?: string): boolean {
  if (!auth401BreakerOpen) return false
  return !isAuthLoginUrl(url)
}

/** 判断 URL 是否为登录接口（豁免熔断与计数）。 */
export function isAuthLoginUrl(url?: string): boolean {
  if (!url) return false
  // axios 请求 url 相对 baseURL（如 /auth/login、auth/login），也可能被传入完整
  // 路径（http://host/api/v1/auth/login）——按路径末段匹配，兼容三种形态
  return /(^|\/)auth\/login$/.test(String(url))
}

/** 响应拦截器调用：401 且非登录接口时计数；达到阈值即打开熔断。 */
export function recordAuth401Failure(url?: string): void {
  if (isAuthLoginUrl(url)) return
  if (auth401BreakerOpen) return
  auth401ConsecutiveCount += 1
  if (auth401ConsecutiveCount >= resolveAuth401BreakerThreshold()) {
    auth401BreakerOpen = true
  }
}

/** 响应拦截器调用：任何非 401 响应到达说明后端/凭据已恢复，清零计数。 */
export function resetAuth401Consecutive(): void {
  auth401ConsecutiveCount = 0
}

/** 登录成功 / 手动登出调用：关闭熔断并清零计数。 */
export function resetAuth401Breaker(): void {
  auth401BreakerOpen = false
  auth401ConsecutiveCount = 0
}

/** 测试辅助：直接注入熔断内部状态（生产代码勿用）。 */
export function __setAuth401BreakerStateForTests(open: boolean, consecutiveCount: number): void {
  auth401BreakerOpen = open
  auth401ConsecutiveCount = consecutiveCount
}
