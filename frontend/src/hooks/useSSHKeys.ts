import { useCallback } from 'react'
import { useAuth } from './useAuth'
import { apiJson } from './apiError'

export interface SSHKey {
  id: number
  name: string
  user_id: number | null
  public_key: string
  fingerprint: string | null
}
export interface SSHKeyInput {
  name: string
  private_key?: string
  passphrase?: string
  generate?: boolean
  instance?: boolean
}
export function useSSHKeys() {
  const { apiCall } = useAuth()
  const request = useCallback(<T,>(path: string, method = 'GET', body?: unknown) =>
    apiJson<T>(apiCall, `/api/ssh-keys${path}`, 'SSH key operation failed', { method, body }), [apiCall])
  const list = useCallback((): Promise<SSHKey[]> => request(''), [request])
  const save = useCallback((body: SSHKeyInput, id?: number): Promise<SSHKey> => request(id === undefined ? '' : `/${id}`, id === undefined ? 'POST' : 'PUT', body), [request])
  const remove = useCallback((id: number) => request(`/${id}`, 'DELETE'), [request])
  return { list, save, remove }
}
