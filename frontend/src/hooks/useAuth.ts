import { useEffect, useCallback, useSyncExternalStore } from 'react'
import { resetUserTimezone, setUserTimezone } from '@/utils/timezones'
import { deleteCookie, getCookie, setCookie } from '@/utils/cookies'

export const SERVER_URL = import.meta.env.VITE_SERVER_URL || ''
export const SESSION_COOKIE_NAME = import.meta.env.VITE_SESSION_COOKIE_NAME || 'session_id'

export const REDIRECT_URI = `${window.location.origin}/`
// A client id only works with the redirect URI it was registered for.
export const CLIENT_ID_KEY = `oauth_client_id:${REDIRECT_URI}`
// Where clients registered for /ui were kept. A refresh doesn't use the redirect
// URI, so their refresh tokens still work.
export const LEGACY_CLIENT_ID_KEY = 'oauth_client_id'

/** Signs this browser in with a session token, the way an OAuth code exchange does. */
export const storeSession = (accessToken: string) => {
  setCookie('access_token', accessToken, 30)
  setCookie(SESSION_COOKIE_NAME, accessToken, 30)
}

const getClientId = () =>
  localStorage.getItem(CLIENT_ID_KEY) ?? localStorage.getItem(LEGACY_CLIENT_ID_KEY)

export interface PersonRef {
  id: number
  display_name: string
}

export interface AuthUser {
  id: number
  name: string
  email: string
  user_type: 'human' | 'bot'
  scopes: string[]
  timezone: string
  modules: string[]
  // The Person linked to this user.
  person: PersonRef | null
}

interface AuthState {
  isAuthenticated: boolean
  isLoading: boolean
  user: AuthUser | null
}

// One auth state per page, shared by every useAuth: each mount asking /auth/me
// on its own took a page load to ~10 requests and tripped the API rate limit.
const LOADING: AuthState = { isAuthenticated: false, isLoading: true, user: null }
const SIGNED_OUT: AuthState = { isAuthenticated: false, isLoading: false, user: null }
let authState = LOADING
let checkStarted = false
// Only the latest check's answer counts: an earlier one may carry the tokens from before a sign-in.
let latestCheck = 0
const listeners = new Set<() => void>()

const setAuthState = (next: AuthState) => {
  authState = next
  listeners.forEach(listener => listener())
}

const subscribe = (listener: () => void) => {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

const signOutPage = () => {
  resetUserTimezone()
  setAuthState(SIGNED_OUT)
}

/** Forgets the page's auth state, as a fresh page load would; tests share one module. */
export const resetAuthState = () => {
  authState = LOADING
  checkStarted = false
  latestCheck = 0
  refreshInFlight = null
}

const dropAuth = () => {
  deleteCookie('access_token')
  deleteCookie('refresh_token')
  deleteCookie(SESSION_COOKIE_NAME)
  localStorage.removeItem(CLIENT_ID_KEY)
  localStorage.removeItem(LEGACY_CLIENT_ID_KEY)
  signOutPage()
}

const authedFetch = (endpoint: string, options: RequestInit, accessToken: string) => {
  // Don't set Content-Type for FormData - browser sets it with boundary
  const headers: Record<string, string> = { Authorization: `Bearer ${accessToken}` }
  if (!(options.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json'
  }
  return fetch(`${SERVER_URL}${endpoint}`, {
    ...options,
    headers: { ...headers, ...(options.headers as Record<string, string>) },
  })
}

// Null when the server rejects the refresh token; throws when it can't answer.
const requestRefresh = async (): Promise<string | null> => {
  const refreshToken = getCookie('refresh_token')
  const clientId = getClientId()
  if (!refreshToken || !clientId) return null

  const response = await fetch(`${SERVER_URL}/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({
      grant_type: 'refresh_token',
      refresh_token: refreshToken,
      client_id: clientId,
    }),
  })
  if (response.status === 400 || response.status === 401) return null
  if (!response.ok) throw new Error(`Token refresh failed (${response.status})`)

  const tokens = await response.json()
  storeSession(tokens.access_token)
  if (tokens.refresh_token) {
    setCookie('refresh_token', tokens.refresh_token, 30)
  }
  return tokens.access_token as string
}

// Refresh tokens are single-use and the server revokes the whole family when
// one is replayed, so concurrent 401s (and tabs, which share the cookies)
// must not each spend the same refresh token. Undefined: the server couldn't
// answer, so the tokens are kept for the next try.
let refreshInFlight: Promise<string | null | undefined> | null = null

const refreshOnce = (staleAccessToken: string) => {
  if (refreshInFlight) return refreshInFlight

  const refresh = async () => {
    const current = getCookie('access_token')
    if (current && current !== staleAccessToken) return current
    try {
      return await requestRefresh()
    } catch (error) {
      console.error('Token refresh failed:', error)
      return undefined
    }
  }
  const locked = navigator.locks
    ? navigator.locks.request('memory-token-refresh', refresh)
    : refresh()

  refreshInFlight = locked.then((accessToken) => {
    refreshInFlight = null
    if (accessToken === null) dropAuth()
    return accessToken
  })
  return refreshInFlight
}

// Make authenticated API calls, refreshing the token at most once on 401
const apiCall = async (endpoint: string, options: RequestInit = {}) => {
  const accessToken = getCookie('access_token')
  if (!accessToken) {
    throw new Error('No access token available')
  }

  const response = await authedFetch(endpoint, options, accessToken)
  if (response.status !== 401) return response
  const freshToken = await refreshOnce(accessToken)
  // Handing back the 401 would read as a lost session to callers like checkAuth.
  if (freshToken === undefined) throw new Error('Could not reach the server to refresh the session')
  return freshToken ? authedFetch(endpoint, options, freshToken) : response
}

const fetchAuth = async (check: number): Promise<boolean> => {
  const accessToken = getCookie('access_token')
  const sessionId = getCookie(SESSION_COOKIE_NAME)
  if (!accessToken && !sessionId) {
    signOutPage()
    return false
  }

  let response: Response | null = null
  let userData = null
  try {
    response = await apiCall('/auth/me')
    if (response.ok) userData = await response.json()
  } catch (error) {
    console.error('Auth check failed:', error)
  }
  if (check !== latestCheck) return authState.isAuthenticated

  // Only a 401 is a verdict on the session; dropping the tokens every tab
  // shares over a network blip or a 5xx would sign them all out.
  if (response?.status === 401) dropAuth()
  if (!userData) {
    signOutPage()
    return false
  }

  setUserTimezone(userData.timezone)
  setAuthState({
    isAuthenticated: true,
    isLoading: false,
    user: {
      id: userData.user_id,
      name: userData.name,
      email: userData.email,
      user_type: userData.user_type,
      scopes: userData.scopes || [],
      timezone: userData.timezone,
      modules: userData.modules || [],
      person: userData.person ?? null,
    },
  })
  return true
}

/** Asks the server who is signed in and updates every useAuth. */
const checkAuth = () => {
  checkStarted = true
  return fetchAuth(++latestCheck)
}

// Logout goes straight to the server: refreshing a session only to delete it
// would just spend the refresh token.
const logout = async () => {
  const accessToken = getCookie('access_token')
  if (accessToken) {
    try {
      await authedFetch('/auth/logout', { method: 'POST' }, accessToken)
    } catch (error) {
      console.error('Logout failed:', error)
    }
  }
  dropAuth()
}

export const useAuth = () => {
  const { isAuthenticated, isLoading, user } = useSyncExternalStore(subscribe, () => authState)

  useEffect(() => {
    if (!checkStarted) checkAuth()
  }, [])

  const hasScope = useCallback((scope: string): boolean => {
    if (!user?.scopes) return false
    return user.scopes.includes('*') || user.scopes.includes(scope)
  }, [user])

  return {
    isAuthenticated,
    isLoading,
    user,
    logout,
    checkAuth,
    apiCall,
    hasScope,
  }
}
