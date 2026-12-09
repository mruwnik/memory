import { useMemo } from 'react'
import { useAuth, PersonRef } from './useAuth'
import { apiError, apiJson, apiSend, JsonRequest } from './apiError'

export type { PersonRef }

/** Outcome of a source's latest sync; a failing streak keeps its start time until a sync succeeds. */
export interface SyncStatus {
  sync_error: string | null
  sync_failing_since: string | null
}

/** A push channel (webhook, events API) that polling caught missing events; cleared when push next delivers. */
export interface PushHealth {
  push_missing_since: string | null
  push_last_miss_at: string | null
  // Push is set up but nothing arrived within PUSH_STALE_HOURS: a quiet source, or broken delivery.
  push_stale: boolean
}

export type LLMKeyChoice = number | 'default' | 'none'
/** Which provider key pays for LLM work (summaries, extraction) on a source's items.
 * Another user's key is never named: choice 'key' with a null key_id. */
export interface LLMKeyView {
  choice: 'default' | 'none' | 'key'
  key_id: number | null
  label: string | null
  provider: string
  paid_by_you: boolean
  runs: boolean
  /** Default spends the payer's keys: only they, an admin, or whoever chose the current key may pick it. */
  can_choose_default: boolean
}

// Types for Email Accounts
export interface EmailAccount extends SyncStatus {
  id: number
  name: string
  email_address: string
  account_type: 'imap' | 'gmail'
  // IMAP fields (nullable for Gmail accounts)
  imap_server: string | null
  imap_port: number | null
  username: string | null
  use_ssl: boolean | null
  // SMTP fields (optional - inferred from IMAP if not set)
  smtp_server: string | null
  smtp_port: number | null
  // Gmail fields
  google_account_id: number | null
  google_account?: { id: number; name: string; email: string } | null
  // Common fields
  folders: string[]
  tags: string[]
  check_interval: number
  last_sync_at: string | null
  active: boolean  // sync enabled
  send_enabled: boolean
  created_at: string
  updated_at: string
  // Access control
  project_id: number | null
  // 'hidden' is a tombstone level (email accounts only) that excludes the
  // account's mail from search/visibility entirely — even for admins.
  sensitivity: 'public' | 'basic' | 'internal' | 'confidential' | 'hidden'
  llm_key: LLMKeyView
}

export interface EmailAccountCreate {
  name: string
  email_address: string
  account_type?: 'imap' | 'gmail'
  // IMAP fields
  imap_server?: string
  imap_port?: number
  username?: string
  password?: string
  use_ssl?: boolean
  // SMTP fields (optional - inferred from IMAP if not set)
  smtp_server?: string
  smtp_port?: number
  // Gmail fields
  google_account_id?: number
  // Common fields
  folders?: string[]
  tags?: string[]
  check_interval?: number
  send_enabled?: boolean
  // Access control
  project_id?: number
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential' | 'hidden'
  llm_key?: LLMKeyChoice
}

export interface EmailAccountUpdate {
  name?: string
  account_type?: 'imap' | 'gmail'
  // IMAP fields
  imap_server?: string
  imap_port?: number
  username?: string
  password?: string
  use_ssl?: boolean
  // SMTP fields (optional - inferred from IMAP if not set)
  smtp_server?: string
  smtp_port?: number
  // Gmail fields
  google_account_id?: number
  // Common fields
  folders?: string[]
  tags?: string[]
  check_interval?: number
  active?: boolean  // sync enabled
  send_enabled?: boolean
  // Access control
  project_id?: number
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential' | 'hidden'
  llm_key?: LLMKeyChoice
}

export interface EmailAccountTestRequest {
  id?: number
  imap_server?: string
  imap_port?: number
  username?: string
  password?: string
  use_ssl?: boolean
}

export interface ImapFolder {
  name: string
  flags: string[]
  selectable: boolean
}

export interface EmailAccountTestResult {
  status: 'success' | 'error'
  message: string
  folders?: ImapFolder[]
}

// Types for Article Feeds
export interface ArticleFeed extends SyncStatus {
  id: number
  url: string
  title: string | null
  description: string | null
  tags: string[]
  check_interval: number
  ingest_delay: number
  last_sync_at: string | null
  active: boolean
  created_at: string
  updated_at: string
  llm_key: LLMKeyView
}

export interface ArticleFeedCreate {
  url: string
  title?: string
  description?: string
  tags?: string[]
  check_interval?: number
  ingest_delay?: number
  active?: boolean
  llm_key?: LLMKeyChoice
}

export interface ArticleFeedUpdate {
  title?: string
  description?: string
  tags?: string[]
  check_interval?: number
  ingest_delay?: number
  active?: boolean
  llm_key?: LLMKeyChoice
}

// Types for GitHub
export interface GithubRepo extends SyncStatus, PushHealth {
  id: number
  // GitHub withheld some fields: items are stored without them, rather than not at all.
  sync_incomplete: boolean
  account_id: number
  owner: string
  name: string
  repo_path: string
  track_issues: boolean
  track_prs: boolean
  track_comments: boolean
  track_project_fields: boolean
  labels_filter: string[]
  state_filter: string | null
  tags: string[]
  check_interval: number
  full_sync_interval: number
  last_sync_at: string | null
  last_full_sync_at: string | null
  active: boolean
  created_at: string
  webhook_status: GithubWebhookStatus | null
  webhook_checked_at: string | null
  last_event_at: string | null
  content_mode: GithubContentMode
}

/** "full" stores and indexes issue and PR text, comments and diffs; "metadata" keeps titles, state and activity but not that text or code. */
export type GithubContentMode = 'full' | 'metadata'

export type GithubWebhookStatus = 'installed' | 'org_hook' | 'missing_permission' | 'rejected' | 'error'

export interface GithubAccount {
  id: number
  name: string
  /** GitHub-verified login for the stored credentials; null if unverified. */
  verified_login: string | null
  auth_type: 'pat' | 'app'
  has_access_token: boolean
  has_private_key: boolean
  webhook_secret_hint: string | null
  webhook_url: string
  app_id: number | null
  installation_id: number | null
  active: boolean
  last_sync_at: string | null
  created_at: string
  updated_at: string
  repos: GithubRepo[]
  /** No event on any active repo lately, however its hooks were installed. */
  push_stale: boolean
  llm_key: LLMKeyView
}

export interface GithubAccountCreate {
  name: string
  auth_type: 'pat' | 'app'
  access_token?: string
  app_id?: number
  installation_id?: number
  private_key?: string
  llm_key?: LLMKeyChoice
}

export interface GithubAccountUpdate {
  name?: string
  access_token?: string
  app_id?: number
  installation_id?: number
  private_key?: string
  active?: boolean
  llm_key?: LLMKeyChoice
}

export interface GithubRepoCreate {
  owner: string
  name: string
  track_issues?: boolean
  track_prs?: boolean
  track_comments?: boolean
  track_project_fields?: boolean
  labels_filter?: string[]
  state_filter?: string
  tags?: string[]
  check_interval?: number
  full_sync_interval?: number
  content_mode?: GithubContentMode
}

export interface GithubRepoUpdate {
  track_issues?: boolean
  track_prs?: boolean
  track_comments?: boolean
  track_project_fields?: boolean
  labels_filter?: string[]
  state_filter?: string
  tags?: string[]
  check_interval?: number
  full_sync_interval?: number
  active?: boolean
  content_mode?: GithubContentMode
}

export interface AvailableRepo {
  owner: string
  name: string
  full_name: string
  description: string | null
  private: boolean
  html_url: string | null
}

export interface AvailableProject {
  number: number
  title: string
  short_description: string | null
  url: string
  public: boolean
  closed: boolean
  items_total_count: number
}

export interface GithubProjectCreate {
  owner: string
  project_number: number
  is_org?: boolean
}

export interface GithubProject {
  id: number
  account_id: number
  node_id: string
  number: number
  owner_type: string
  owner_login: string
  title: string
  short_description: string | null
  readme: string | null
  url: string
  public: boolean
  closed: boolean
  fields: Array<{
    id: string
    name: string
    data_type: string
    options: Record<string, string> | null
  }>
  items_total_count: number
  github_created_at: string | null
  github_updated_at: string | null
  last_sync_at: string | null
  created_at: string
}

// Types for Google OAuth Config
export interface GoogleOAuthConfig {
  id: number
  name: string
  client_id: string
  project_id: string | null
  redirect_uris: string[]
  created_at: string
}

// Types for Google Drive
export interface GoogleFolder extends SyncStatus {
  id: number
  folder_id: string
  folder_name: string
  folder_path: string | null
  recursive: boolean
  include_shared: boolean
  tags: string[]
  check_interval: number
  last_sync_at: string | null
  active: boolean
  exclude_folder_ids: string[]
  // Access control
  project_id: number | null
  sensitivity: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key: LLMKeyView
}

export interface GoogleAccount extends SyncStatus {
  id: number
  name: string
  email: string
  active: boolean
  last_sync_at: string | null
  folders: GoogleFolder[]
}

export interface GoogleFolderCreate {
  folder_id: string
  folder_name: string
  recursive?: boolean
  include_shared?: boolean
  tags?: string[]
  check_interval?: number
  // Access control
  project_id?: number
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key?: LLMKeyChoice
}

export interface GoogleFolderUpdate {
  folder_name?: string
  recursive?: boolean
  include_shared?: boolean
  tags?: string[]
  check_interval?: number
  active?: boolean
  exclude_folder_ids?: string[]
  // Access control; null clears the project
  project_id?: number | null
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key?: LLMKeyChoice
}

// Types for Google OAuth scopes
export interface GoogleScopeInfo {
  scope: string
  label: string
  description: string
}

export type GoogleAvailableScopes = Record<string, GoogleScopeInfo>

// Types for Google Drive browsing
export interface DriveItem {
  id: string
  name: string
  mime_type: string
  is_folder: boolean
  size: number | null
  modified_at: string | null
}

export interface BrowseResponse {
  folder_id: string
  folder_name: string
  parent_id: string | null
  items: DriveItem[]
  next_page_token: string | null
}

// Types for Calendar Accounts
export interface CalendarGoogleAccountInfo {
  id: number
  name: string
  email: string
}

export interface CalendarAccount extends SyncStatus {
  id: number
  name: string
  calendar_type: 'caldav' | 'google'
  caldav_url: string | null
  caldav_username: string | null
  google_account_id: number | null
  google_account: CalendarGoogleAccountInfo | null
  calendar_ids: string[]
  tags: string[]
  check_interval: number
  days_back: number
  sync_future_days: number
  last_sync_at: string | null
  active: boolean
  created_at: string
  updated_at: string
  // Access control
  project_id: number | null
  sensitivity: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key: LLMKeyView
}

export interface CalendarAccountCreate {
  name: string
  calendar_type: 'caldav' | 'google'
  caldav_url?: string
  caldav_username?: string
  caldav_password?: string
  google_account_id?: number
  calendar_ids?: string[]
  tags?: string[]
  check_interval?: number
  days_back?: number
  sync_future_days?: number
  // Access control
  project_id?: number
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key?: LLMKeyChoice
}

export interface CalendarAccountUpdate {
  name?: string
  caldav_url?: string
  caldav_username?: string
  caldav_password?: string
  google_account_id?: number
  calendar_ids?: string[]
  tags?: string[]
  check_interval?: number
  days_back?: number
  sync_future_days?: number
  active?: boolean
  // Access control
  project_id?: number
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key?: LLMKeyChoice
}

// Types for Transcript Accounts (Fireflies, etc.)
export interface TranscriptAccount extends SyncStatus {
  id: number
  name: string
  provider: string
  has_api_key: boolean
  // Last 4 chars of the push secret; the secret itself is only returned when generated.
  webhook_secret_hint: string | null
  ingest_url: string
  polls: boolean
  tags: string[]
  last_sync_at: string | null
  active: boolean
  created_at: string
  updated_at: string
  // Access control
  project_id: number | null
  sensitivity: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key: LLMKeyView
  create_tasks: boolean
  // Action items become tasks only for these people; empty means everyone.
  task_people: PersonRef[]
  // The Person linked to the account's owner.
  owner_person: PersonRef | null
}

export interface TranscriptAccountCreate {
  name: string
  provider: string
  // Required for polling providers; push-only providers have none.
  api_key?: string
  tags?: string[]
  project_id?: number
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key?: LLMKeyChoice
  create_tasks?: boolean
  task_person_ids?: number[]
}

export interface TranscriptAccountUpdate {
  name?: string
  // Omit to keep current; non-empty string to rotate.
  api_key?: string
  tags?: string[]
  active?: boolean
  project_id?: number
  sensitivity?: 'public' | 'basic' | 'internal' | 'confidential'
  llm_key?: LLMKeyChoice
  create_tasks?: boolean
  // Omit to keep current; [] makes tasks for every action item.
  task_person_ids?: number[]
}

export interface GithubWebhookSecret {
  secret: string
  webhook_secret_hint: string
  webhook_url: string
}

export interface TranscriptWebhookSecret {
  secret: string
  webhook_secret_hint: string
  ingest_url: string
}

// Celery task response (for async jobs)
export interface CeleryTaskResponse {
  task_id: string
  status: string
}

export interface ForumSettings {
  active: boolean
  check_interval: number
  days_back: number
  max_items: number
  ingest_delay: number
  min_karma: number
  af: boolean
  comments_enabled: boolean
  min_comment_karma: number
  comment_recheck_divisor: number
  comment_recheck_max_days: number
  comment_max_age_days: number
  max_comment_fetches: number
}

export interface ForumSummary {
  posts: number
  comments: number
  newest_post: { title: string | null; url: string | null; published_at: string | null } | null
  last_sync_at: string | null
  last_sync_result: Record<string, unknown> | null
  sync_error: string | null
  settings: ForumSettings
}

/** What each Sources tab lists, how many of those are failing to sync or missing push events, keyed by tab value. */
export type SourceTabCounts = Partial<Record<string, { count: number; failing: number; push_missing: number }>>

export const useSources = () => {
  const { apiCall } = useAuth()
  return useMemo(() => {
    const json = <T,>(path: string, fallback: string, request?: JsonRequest) => apiJson<T>(apiCall, path, fallback, request)
    const send = (path: string, fallback: string, request?: JsonRequest) => apiSend(apiCall, path, fallback, request)
    return {
      getSourceTabCounts: (userId?: number) => json<SourceTabCounts>('/source-tabs', 'Failed to fetch source counts', { userId }),

      // Forums
      getForumSummary: () => json<ForumSummary>('/forums/summary', 'Failed to fetch forum summary'),
      updateForumSettings: (settings: ForumSettings) => json<ForumSettings>('/forums/settings', 'Failed to save forum settings', { method: 'PUT', body: settings }),

      // Email Accounts
      listEmailAccounts: (userId?: number) => json<EmailAccount[]>('/email-accounts', 'Failed to fetch email accounts', { userId }),
      createEmailAccount: (data: EmailAccountCreate) => json<EmailAccount>('/email-accounts', 'Failed to create email account', { method: 'POST', body: data }),
      updateEmailAccount: (id: number, data: EmailAccountUpdate) => json<EmailAccount>(`/email-accounts/${id}`, 'Failed to update email account', { method: 'PATCH', body: data }),
      deleteEmailAccount: (id: number) => send(`/email-accounts/${id}`, 'Failed to delete email account', { method: 'DELETE' }),
      syncEmailAccount: (id: number) => json<CeleryTaskResponse>(`/email-accounts/${id}/sync`, 'Failed to sync email account', { method: 'POST' }),
      testEmailAccount: (body: EmailAccountTestRequest) => json<EmailAccountTestResult>('/email-accounts/test', 'Failed to test email account', { method: 'POST', body }),
      listGmailFolders: (googleAccountId: number) => json<ImapFolder[]>(`/email-accounts/gmail/${googleAccountId}/folders`, 'Failed to load Gmail folders'),

      // Article Feeds
      listArticleFeeds: (userId?: number) => json<ArticleFeed[]>('/article-feeds', 'Failed to fetch article feeds', { userId }),
      createArticleFeed: (data: ArticleFeedCreate) => json<ArticleFeed>('/article-feeds', 'Failed to create article feed', { method: 'POST', body: data }),
      updateArticleFeed: (id: number, data: ArticleFeedUpdate) => json<ArticleFeed>(`/article-feeds/${id}`, 'Failed to update article feed', { method: 'PATCH', body: data }),
      deleteArticleFeed: (id: number) => send(`/article-feeds/${id}`, 'Failed to delete article feed', { method: 'DELETE' }),
      syncArticleFeed: (id: number) => json<CeleryTaskResponse>(`/article-feeds/${id}/sync`, 'Failed to sync article feed', { method: 'POST' }),

      // GitHub Accounts
      listGithubAccounts: (userId?: number) => json<GithubAccount[]>('/github/accounts', 'Failed to fetch GitHub accounts', { userId }),
      createGithubAccount: (data: GithubAccountCreate) => json<GithubAccount>('/github/accounts', 'Failed to create GitHub account', { method: 'POST', body: data }),
      updateGithubAccount: (id: number, data: GithubAccountUpdate) => json<GithubAccount>(`/github/accounts/${id}`, 'Failed to update GitHub account', { method: 'PATCH', body: data }),
      deleteGithubAccount: (id: number) => send(`/github/accounts/${id}`, 'Failed to delete GitHub account', { method: 'DELETE' }),
      validateGithubAccount: (id: number) => json<{ status: string; message: string }>(`/github/accounts/${id}/validate`, 'Failed to validate GitHub account', { method: 'POST' }),
      generateGithubWebhookSecret: (id: number) => json<GithubWebhookSecret>(`/github/accounts/${id}/webhook-secret`, 'Failed to generate webhook secret', { method: 'POST' }),
      deleteGithubWebhookSecret: (id: number) => json<GithubAccount>(`/github/accounts/${id}/webhook-secret`, 'Failed to remove webhook secret', { method: 'DELETE' }),
      installGithubWebhooks: (id: number) => send(`/github/accounts/${id}/webhooks/install`, 'Failed to install webhooks', { method: 'POST' }),
      listAvailableRepos: (accountId: number, refresh = false) => json<AvailableRepo[]>(`/github/accounts/${accountId}/available-repos${refresh ? '?refresh=true' : ''}`, 'Failed to fetch available repos'),

      // GitHub Repos
      addGithubRepo: (accountId: number, data: GithubRepoCreate) => json<GithubRepo>(`/github/accounts/${accountId}/repos`, 'Failed to add GitHub repo', { method: 'POST', body: data }),
      updateGithubRepo: (accountId: number, repoId: number, data: GithubRepoUpdate) => json<GithubRepo>(`/github/accounts/${accountId}/repos/${repoId}`, 'Failed to update GitHub repo', { method: 'PATCH', body: data }),
      deleteGithubRepo: (accountId: number, repoId: number) => send(`/github/accounts/${accountId}/repos/${repoId}`, 'Failed to delete GitHub repo', { method: 'DELETE' }),
      syncGithubRepo: (accountId: number, repoId: number, forceFull = false) => json<CeleryTaskResponse>(`/github/accounts/${accountId}/repos/${repoId}/sync?force_full=${forceFull}`, 'Failed to sync GitHub repo', { method: 'POST' }),

      // GitHub Projects
      listGithubProjects: (owner?: string, includeClosed = false) => {
        const params = new URLSearchParams()
        if (owner) params.append('owner', owner)
        if (includeClosed) params.append('include_closed', 'true')
        const url = params.toString() ? `/github/projects?${params}` : '/github/projects'
        return json<GithubProject[]>(url, 'Failed to fetch GitHub projects')
      },
      listAccountProjects: (accountId: number, includeClosed = false) => {
        const params = new URLSearchParams()
        if (includeClosed) params.append('include_closed', 'true')
        const url = params.toString()
          ? `/github/accounts/${accountId}/projects?${params}`
          : `/github/accounts/${accountId}/projects`
        return json<GithubProject[]>(url, 'Failed to fetch account projects')
      },
      listAvailableProjects: (
        accountId: number,
        owner: string,
        isOrg = true,
        includeClosed = false
      ) => {
        const params = new URLSearchParams({
          owner,
          is_org: isOrg.toString(),
          include_closed: includeClosed.toString(),
        })
        return json<AvailableProject[]>(`/github/accounts/${accountId}/available-projects?${params}`, 'Failed to fetch available projects')
      },
      addGithubProject: (accountId: number, data: GithubProjectCreate) => json<GithubProject>(`/github/accounts/${accountId}/projects`, 'Failed to add GitHub project', { method: 'POST', body: data }),
      syncGithubProjects: (owner: string, isOrg = true, includeClosed = false) => {
        const params = new URLSearchParams({
          owner,
          is_org: isOrg.toString(),
          include_closed: includeClosed.toString(),
        })
        return json<CeleryTaskResponse>(`/github/projects/sync?${params}`, 'Failed to sync GitHub projects', { method: 'POST' })
      },
      deleteGithubProject: (projectId: number) => send(`/github/projects/${projectId}`, 'Failed to delete GitHub project', { method: 'DELETE' }),

      // Google Drive
      listGoogleAccounts: (userId?: number) => json<GoogleAccount[]>('/google-drive/accounts', 'Failed to fetch Google accounts', { userId }),
      getGoogleAvailableScopes: async () =>
        (await json<{ scopes: GoogleAvailableScopes }>('/google-drive/available-scopes', 'Failed to fetch available scopes')).scopes,
      getGoogleAuthUrl: (scopes?: string[]) => {
        const params = scopes && scopes.length > 0
          ? '?' + scopes.map(s => `scopes=${encodeURIComponent(s)}`).join('&')
          : ''
        return json<{ authorization_url: string }>(`/google-drive/authorize${params}`, 'Failed to get Google auth URL')
      },
      deleteGoogleAccount: (id: number) => send(`/google-drive/accounts/${id}`, 'Failed to delete Google account', { method: 'DELETE' }),
      reauthorizeGoogleAccount: (id: number, scopes?: string[]) => json<{ authorization_url: string }>(`/google-drive/accounts/${id}/reauthorize`, 'Failed to get reauthorization URL', { method: 'POST', body: { scopes } }),
      browseGoogleDrive: (
        accountId: number,
        folderId: string = 'root',
        pageToken?: string
      ) => {
        const params = new URLSearchParams({ folder_id: folderId })
        if (pageToken) params.append('page_token', pageToken)
        return json<BrowseResponse>(`/google-drive/accounts/${accountId}/browse?${params}`, 'Failed to browse Google Drive')
      },
      addGoogleFolder: (accountId: number, data: GoogleFolderCreate) => json<GoogleFolder>(`/google-drive/accounts/${accountId}/folders`, 'Failed to add Google folder', { method: 'POST', body: data }),
      updateGoogleFolder: (accountId: number, folderId: number, data: GoogleFolderUpdate) => json<GoogleFolder>(`/google-drive/accounts/${accountId}/folders/${folderId}`, 'Failed to update Google folder', { method: 'PATCH', body: data }),
      deleteGoogleFolder: (accountId: number, folderId: number) => send(`/google-drive/accounts/${accountId}/folders/${folderId}`, 'Failed to delete Google folder', { method: 'DELETE' }),
      syncGoogleFolder: (accountId: number, folderId: number, forceFull = false) => json<CeleryTaskResponse>(`/google-drive/accounts/${accountId}/folders/${folderId}/sync?force_full=${forceFull}`, 'Failed to sync Google folder', { method: 'POST' }),

      // Google OAuth Config
      getGoogleOAuthConfig: async (): Promise<GoogleOAuthConfig | null> => {
        const response = await apiCall('/google-drive/config')
        if (!response.ok) {
          if (response.status === 404) return null
          throw await apiError(response, 'Failed to fetch Google OAuth config')
        }
        return response.json()
      },
      uploadGoogleOAuthConfig: async (file: File): Promise<GoogleOAuthConfig> => {
        const formData = new FormData()
        formData.append('file', file)
        const response = await apiCall('/google-drive/config', { method: 'POST', body: formData })
        if (!response.ok) throw await apiError(response, 'Failed to upload OAuth config')
        return response.json()
      },
      deleteGoogleOAuthConfig: () => send('/google-drive/config', 'Failed to delete Google OAuth config', { method: 'DELETE' }),

      // Calendar Accounts
      listCalendarAccounts: (userId?: number) => json<CalendarAccount[]>('/calendar-accounts', 'Failed to fetch calendar accounts', { userId }),
      createCalendarAccount: (data: CalendarAccountCreate) => json<CalendarAccount>('/calendar-accounts', 'Failed to create calendar account', { method: 'POST', body: data }),
      updateCalendarAccount: (id: number, data: CalendarAccountUpdate) => json<CalendarAccount>(`/calendar-accounts/${id}`, 'Failed to update calendar account', { method: 'PATCH', body: data }),
      deleteCalendarAccount: (id: number) => send(`/calendar-accounts/${id}`, 'Failed to delete calendar account', { method: 'DELETE' }),
      syncCalendarAccount: (id: number, forceFull = false) => json<CeleryTaskResponse>(`/calendar-accounts/${id}/sync?force_full=${forceFull}`, 'Failed to sync calendar account', { method: 'POST' }),

      // Transcript Accounts
      listTranscriptProviders: () => json<{ providers: string[]; push_only: string[] }>('/transcript-accounts/providers', 'Failed to fetch transcript providers'),
      listTranscriptAccounts: (userId?: number) => json<TranscriptAccount[]>('/transcript-accounts', 'Failed to fetch transcript accounts', { userId }),
      createTranscriptAccount: (data: TranscriptAccountCreate) => json<TranscriptAccount>('/transcript-accounts', 'Failed to create transcript account', { method: 'POST', body: data }),
      updateTranscriptAccount: (id: number, data: TranscriptAccountUpdate) => json<TranscriptAccount>(`/transcript-accounts/${id}`, 'Failed to update transcript account', { method: 'PATCH', body: data }),
      deleteTranscriptAccount: (id: number) => send(`/transcript-accounts/${id}`, 'Failed to delete transcript account', { method: 'DELETE' }),
      syncTranscriptAccount: (id: number) => json<CeleryTaskResponse>(`/transcript-accounts/${id}/sync`, 'Failed to sync transcript account', { method: 'POST' }),
      rescanTranscriptAccount: (id: number) => json<CeleryTaskResponse>(`/transcript-accounts/${id}/rescan`, 'Failed to rescan transcript account', { method: 'POST' }),
      generateTranscriptWebhookSecret: (id: number) => json<TranscriptWebhookSecret>(`/transcript-accounts/${id}/webhook-secret`, 'Failed to generate webhook secret', { method: 'POST' }),
      deleteTranscriptWebhookSecret: (id: number) => json<TranscriptAccount>(`/transcript-accounts/${id}/webhook-secret`, 'Failed to remove webhook secret', { method: 'DELETE' }),

      // Photos
      deletePhoto: (id: number) => send(`/photos/${id}`, 'Failed to delete photo', { method: 'DELETE' }),
    }
  }, [apiCall])
}
