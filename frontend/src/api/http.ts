import axios from 'axios'
import qs from 'qs'
import {
  goLogin,
  isLoginPage,
  markForceLogout,
  isAuth401BreakerOpen,
  isAuthLoginUrl,
  recordAuth401Failure,
  resetAuth401Consecutive,
} from '@/utils/navigation'

/**
 * 解析后端 base URL,优先级:
 * 1. 打包版启动器注入的 window.__APP_CONFIG__.apiBaseUrl(如 http://127.0.0.1:8001)
 * 2. import.meta.env.VITE_API_BASE_URL(开发模式默认 /api/v1,搭配 vite proxy)
 *
 * 关联 spec: docs/superpowers/specs/2026-08-16-packaged-frontend-static-serving-design.md
 */
function resolveApiBaseUrl(): string {
  const runtime = (window as unknown as { __APP_CONFIG__?: { apiBaseUrl?: string } }).__APP_CONFIG__
  if (runtime?.apiBaseUrl) return runtime.apiBaseUrl
  return import.meta.env.VITE_API_BASE_URL || '/api/v1'
}

export const http = axios.create({
  baseURL: resolveApiBaseUrl(),
  timeout: Number(import.meta.env.VITE_API_TIMEOUT_MS),
  paramsSerializer: (params) => qs.stringify(params, { arrayFormat: 'repeat' }),
})
http.interceptors.request.use((config) => {
  // 401 熔断:连续 401 达阈值后短路一切非登录请求(零网络流量),
  // 避免过期 token 期间轮询/竞态请求逐个真打后端吃 401(HTTP 401 Storm,2026-11-12)。
  if (isAuth401BreakerOpen(config.url)) {
    return Promise.reject(
      new axios.Cancel(`401 breaker open: request to ${config.url} blocked client-side`),
    )
  }
  const token = localStorage.getItem('token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})
http.interceptors.response.use(
  (r) => {
    resetAuth401Consecutive()
    return r
  },
  (e) => {
    if (e.response?.status === 401) {
      recordAuth401Failure(e.config?.url)
    }
    if (
      e.response?.status === 401 &&
      !isLoginPage() &&
      !e.config?.skipAuthRedirect &&
      !isAuthLoginUrl(e.config?.url)
    ) {
      localStorage.removeItem('token')
      markForceLogout()
      import('@/stores/user').then(({ useUserStore }) => {
        try {
          useUserStore().clear()
        } catch {
          /* pinia 未就绪时静默 */
        }
      })
      goLogin()
    }
    return Promise.reject(e)
  },
)
