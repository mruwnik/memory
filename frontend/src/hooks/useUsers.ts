import { useMemo } from 'react'
import { useAuth } from './useAuth'
import { apiError, apiJson, apiSend, JsonRequest } from './apiError'

export interface User {
  id: number
  name: string
  email: string
  user_type: 'human' | 'bot'
  scopes: string[]
  timezone: string
  api_key_count: number
  created_at?: string
}

export interface UserCreate {
  name: string
  email: string
  password?: string
  user_type?: 'human' | 'bot'
  scopes?: string[]
}

export interface UserUpdate {
  name?: string
  email?: string
  scopes?: string[]
  timezone?: string
  // Required to change your own email.
  current_password?: string
}

export interface PasswordChange {
  current_password: string
  new_password: string
}

export interface ApiKeyResponse {
  key: string
}

export interface ApiKey {
  id: number
  name: string | null
  key_type: string
  /** null: the key acts with its owner's current scopes. */
  scopes: string[] | null
  created_at: string | null
  expires_at: string | null
  last_used_at: string | null
  revoked: boolean
  key_preview: string
}

export interface ApiKeyCreate {
  name?: string
  key_type: string
  scopes: string[] | null
  expires_in_days: number | null
}

export interface ScopeInfo {
  value: string
  label: string
  description: string
  category: string
}

export const useUsers = () => {
  const { apiCall } = useAuth()
  return useMemo(() => {
    const json = <T,>(path: string, fallback: string, request?: JsonRequest) => apiJson<T>(apiCall, path, fallback, request)
    const send = (path: string, fallback: string, request?: JsonRequest) => apiSend(apiCall, path, fallback, request)
    return {
      listUsers: async (): Promise<User[]> => {
        const response = await apiCall('/api/users')
        if (!response.ok) {
          if (response.status === 403) throw new Error('Insufficient permissions')
          throw await apiError(response, 'Failed to fetch users')
        }
        return response.json()
      },
      listScopes: async (): Promise<ScopeInfo[]> => {
        const response = await apiCall('/api/users/scopes')
        if (!response.ok) {
          if (response.status === 403) throw new Error('Insufficient permissions')
          throw await apiError(response, 'Failed to fetch available scopes')
        }
        return response.json()
      },
      getCurrentUser: () => json<User>('/api/users/me', 'Failed to fetch current user'),
      createUser: (data: UserCreate) => json<User>('/api/users', 'Failed to create user', { method: 'POST', body: data }),
      updateUser: (id: number, data: UserUpdate) => json<User>(`/api/users/${id}`, 'Failed to update user', { method: 'PATCH', body: data }),
      deleteUser: (id: number) => send(`/api/users/${id}`, 'Failed to delete user', { method: 'DELETE' }),
      regenerateApiKey: (id: number) => json<ApiKeyResponse>(`/api/users/${id}/api-keys`, 'Failed to regenerate API key', { method: 'POST', body: { name: 'Default API Key', revoke_existing: true } }),
      listApiKeys: (userId: number) => json<ApiKey[]>(`/api/users/${userId}/api-keys`, 'Failed to fetch API keys'),
      listApiKeyTypes: () => json<string[]>('/api/users/api-key-types', 'Failed to fetch API key types'),
      createApiKey: (userId: number, data: ApiKeyCreate) => json<ApiKey & ApiKeyResponse>(`/api/users/${userId}/api-keys`, 'Failed to create API key', { method: 'POST', body: data }),
      revokeApiKey: (userId: number, keyId: number) => send(`/api/users/${userId}/api-keys/${keyId}`, 'Failed to revoke API key', { method: 'DELETE' }),
      changePassword: (data: PasswordChange) => send('/api/users/me/change-password', 'Failed to change password', { method: 'POST', body: data }),

      // Admin-only; the server also signs the user out everywhere
      resetPassword: (id: number, newPassword: string) => send(`/api/users/${id}/reset-password`, 'Failed to reset password', { method: 'POST', body: { new_password: newPassword } }),
    }
  }, [apiCall])
}
