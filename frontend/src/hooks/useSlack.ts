import { useMemo } from 'react'
import { useAuth } from './useAuth'
import type { SlackAppSetupState } from './useSlackWizard'
import type { LLMKeyChoice, LLMKeyView, PushHealth, SyncStatus } from './useSources'
import { apiError, apiJson, apiSend, JsonRequest } from './apiError'

// Types for Slack Workspaces
export interface SlackWorkspaceApp extends PushHealth {
  id: number
  name: string
  setup_state: SlackAppSetupState
  is_owner: boolean
  last_event_at: string | null
}

export interface SlackWorkspace extends SyncStatus {
  id: string
  name: string
  domain: string | null
  collect_messages: boolean
  sync_interval_seconds: number
  event_reconcile_interval_seconds: number
  effective_sync_interval_seconds: number
  last_sync_at: string | null
  channel_count: number
  connected_users: number
  user_connected: boolean
  // Why a collecting workspace won't be polled; null when it will be
  poll_blocker: string | null
  sync_stale: boolean
  apps: SlackWorkspaceApp[]
  // Whether the current user may change this workspace's and its channels' settings:
  // its owner (the first user to connect it) or an admin
  can_manage: boolean
  // Access control
  project_id: number | null
  sensitivity: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key: LLMKeyView
}

export interface SlackWorkspaceUpdate {
  collect_messages?: boolean
  sync_interval_seconds?: number
  event_reconcile_interval_seconds?: number
  // Access control
  project_id?: number | null
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key?: LLMKeyChoice
}

// Types for Slack Channels
export interface SlackChannel {
  id: string
  workspace_id: string
  name: string
  channel_type: string
  is_private: boolean
  is_archived: boolean
  collect_messages: boolean | null
  effective_collect: boolean
  last_message_ts: string | null
  // Access control
  project_id: number | null
  sensitivity: 'public' | 'basic' | 'internal' | 'confidential'
  // Whether the current user may switch off collection here, even without managing the workspace
  can_switch_off: boolean
}

export interface SlackChannelUpdate {
  collect_messages?: boolean | null
  // Access control
  project_id?: number | null
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
}

export const useSlack = () => {
  const { apiCall } = useAuth()
  return useMemo(() => {
    const json = <T,>(path: string, fallback: string, request?: JsonRequest) => apiJson<T>(apiCall, path, fallback, request)
    const send = (path: string, fallback: string, request?: JsonRequest) => apiSend(apiCall, path, fallback, request)
    return {
      // Workspace Operations
      listWorkspaces: (userId?: number) => json<SlackWorkspace[]>('/slack/workspaces', 'Failed to fetch Slack workspaces', { userId }),
      getWorkspace: (workspaceId: string) => json<SlackWorkspace>(`/slack/workspaces/${workspaceId}`, 'Failed to fetch workspace'),
      updateWorkspace: (workspaceId: string, data: SlackWorkspaceUpdate) => json<SlackWorkspace>(`/slack/workspaces/${workspaceId}`, 'Failed to update workspace', { method: 'PATCH', body: data }),
      deleteWorkspace: (workspaceId: string) => send(`/slack/workspaces/${workspaceId}`, 'Failed to disconnect workspace', { method: 'DELETE' }),
      triggerSync: (workspaceId: string) => json<{ status: string }>(`/slack/workspaces/${workspaceId}/sync`, 'Failed to trigger sync', { method: 'POST' }),

      // Channel Operations
      listChannels: async (workspaceId: string, channelType?: string): Promise<SlackChannel[]> => {
        const url = channelType
          ? `/slack/workspaces/${workspaceId}/channels?channel_type=${channelType}`
          : `/slack/workspaces/${workspaceId}/channels`
        const response = await apiCall(url)
        if (!response.ok) throw await apiError(response, 'Failed to fetch channels')
        return response.json()
      },
      updateChannel: (channelId: string, data: SlackChannelUpdate) => json<SlackChannel>(`/slack/channels/${channelId}`, 'Failed to update channel', { method: 'PATCH', body: data }),
    }
  }, [apiCall])
}
