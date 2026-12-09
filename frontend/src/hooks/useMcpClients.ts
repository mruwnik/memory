import { useCallback } from 'react'
import { useAuth } from './useAuth'
import { apiError } from './apiError'

export interface McpClientUser { id: number; name: string; email: string }

export interface McpClient {
  client_id: string
  name: string
  redirect_uris: string[]
  client_uri: string | null
  token_endpoint_auth_method: string
  created_at: string
  last_token_at: string | null
  granted_scopes: string[]
  web_ui: boolean
  // The client this browser is signed in through.
  current: boolean
  users: McpClientUser[]
}

export interface GrantableScope { value: string; label: string; description: string; category: string }

export function useMcpClients() {
  const { apiCall } = useAuth()
  const request = useCallback(async (path: string, method = 'GET', body?: unknown) => {
    const response = await apiCall(`/api/mcp-clients${path}`, { method, ...(body === undefined ? {} : { body: JSON.stringify(body) }) })
    if (!response.ok) throw await apiError(response, 'MCP client operation failed')
    return response.json()
  }, [apiCall])
  const list = useCallback((): Promise<McpClient[]> => request(''), [request])
  const scopes = useCallback((): Promise<GrantableScope[]> => request('/scopes'), [request])
  const setScopes = useCallback((clientId: string, granted: string[]): Promise<McpClient> =>
    request(`/${encodeURIComponent(clientId)}`, 'PATCH', { scopes: granted }), [request])
  const remove = useCallback((clientId: string) => request(`/${encodeURIComponent(clientId)}`, 'DELETE'), [request])
  return { list, scopes, setScopes, remove }
}
