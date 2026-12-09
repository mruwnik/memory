import { beforeEach, expect, it, vi } from 'vitest'
import { renderWithUser, screen, waitFor, within } from '@/test/utils'
import type { McpClient } from '@/hooks/useMcpClients'
import type { SettingRow } from '@/hooks/useSettings'

const list = vi.fn()
const scopes = vi.fn()
const setScopes = vi.fn()
const remove = vi.fn()
const hasScope = vi.fn()
const getSettings = vi.fn()
const updateSettings = vi.fn()
vi.mock('@/hooks/useMcpClients', () => ({ useMcpClients: () => ({ list, scopes, setScopes, remove }) }))
vi.mock('@/hooks/useSettings', () => ({ useSettings: () => ({ getSettings, updateSettings }) }))
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ hasScope }) }))
import { McpClientsPage } from './McpClientsPage'

const client = (overrides: Partial<McpClient> = {}): McpClient => ({
  client_id: 'c1',
  name: 'Claude',
  redirect_uris: ['https://claude.ai/api/mcp/auth_callback'],
  client_uri: null,
  token_endpoint_auth_method: 'none',
  created_at: '2026-12-01T10:00:00Z',
  last_token_at: '2026-12-07T10:00:00Z',
  granted_scopes: ['read'],
  web_ui: false,
  current: false,
  users: [{ id: 1, name: 'Alice', email: 'alice@example.com' }],
  ...overrides,
})

const SCOPES = [
  { value: 'read', label: 'Read', description: 'Search', category: 'core' },
  { value: 'write', label: 'Write', description: 'Create', category: 'core' },
  { value: 'notes', label: 'Notes', description: 'View notes', category: 'core' },
]

beforeEach(() => {
  vi.clearAllMocks()
  hasScope.mockReturnValue(false)
  scopes.mockResolvedValue(SCOPES)
  setScopes.mockResolvedValue(client())
  remove.mockResolvedValue({})
  getSettings.mockResolvedValue({ settings: [], restart_pending: false, self_restart: false })
})

it('lists clients with where they redirect and what they may do', async () => {
  list.mockResolvedValue([client()])
  renderWithUser(<McpClientsPage />)

  const row = (await screen.findByText('Claude')).closest('li')!
  expect(within(row).getByText('claude.ai')).toBeInTheDocument()
  expect(within(row).getByText('Scopes: read')).toBeInTheDocument()
  expect(within(row).queryByText('full access')).not.toBeInTheDocument()
  expect(within(row).queryByText(/Used by/)).not.toBeInTheDocument()
})

it('shows admins who uses each client', async () => {
  hasScope.mockReturnValue(true)
  list.mockResolvedValue([client()])
  renderWithUser(<McpClientsPage />)

  expect(await screen.findByText('Used by alice@example.com')).toBeInTheDocument()
})

it('grants a client the scopes picked from those the user holds', async () => {
  list.mockResolvedValue([client()])
  const { user } = renderWithUser(<McpClientsPage />)

  await user.click(await screen.findByRole('button', { name: 'Edit scopes' }))
  expect(screen.getByRole('checkbox', { name: /^Read Search/ })).toBeChecked()
  await user.click(screen.getByRole('checkbox', { name: /^Notes View/ }))
  await user.click(screen.getByRole('button', { name: 'Save scopes' }))

  await waitFor(() => expect(setScopes).toHaveBeenCalledWith('c1', ['notes', 'read']))
})

it('starts a full-access client with every offered scope ticked', async () => {
  list.mockResolvedValue([client({ granted_scopes: ['*'] })])
  const { user } = renderWithUser(<McpClientsPage />)

  await user.click(await screen.findByRole('button', { name: 'Edit scopes' }))

  expect(screen.getAllByRole('checkbox').every(box => (box as HTMLInputElement).checked)).toBe(true)
})

it.each([
  { admin: false, current: false, deletable: false },
  { admin: true, current: true, deletable: false },
  { admin: true, current: false, deletable: true },
])('never narrows a web UI client; only an admin deletes one, and not their own (%o)', async ({ admin, current, deletable }) => {
  hasScope.mockReturnValue(admin)
  list.mockResolvedValue([client({ web_ui: true, current, granted_scopes: ['*'], name: 'React Memory App' })])
  renderWithUser(<McpClientsPage />)

  expect(await screen.findByText('web UI')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Edit scopes' })).not.toBeInTheDocument()
  expect(!!screen.queryByRole('button', { name: 'Delete' })).toBe(deletable)
})

it('deletes a client after confirming', async () => {
  list.mockResolvedValue([client()])
  const { user } = renderWithUser(<McpClientsPage />)

  await user.click(await screen.findByRole('button', { name: 'Delete' }))
  list.mockResolvedValue([])
  await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }))

  await waitFor(() => expect(remove).toHaveBeenCalledWith('c1'))
  expect(await screen.findByText('No MCP clients have connected yet')).toBeInTheDocument()
})

const defaultScopes = (overrides: Partial<SettingRow> = {}): SettingRow => ({
  key: 'mcp_client_default_scopes',
  kind: 'list',
  applies: 'live',
  description: 'Default client scopes',
  env_var: 'MCP_CLIENT_DEFAULT_SCOPES',
  source: 'default',
  locked: false,
  set: false,
  value: ['read'],
  key_hint: null,
  choices: ['notes', 'read', 'write'],
  pending_restart: false,
  error: null,
  module: null,
  mcp_servers: [],
  ...overrides,
})

const settingsWith = (row: SettingRow) => ({ settings: [row], restart_pending: false, self_restart: false })

it('lets an admin save the default scopes for new clients', async () => {
  hasScope.mockReturnValue(true)
  list.mockResolvedValue([])
  getSettings.mockResolvedValue(settingsWith(defaultScopes()))
  updateSettings.mockResolvedValue(settingsWith(defaultScopes({ value: ['read', 'notes'], source: 'ui' })))
  const { user } = renderWithUser(<McpClientsPage />)

  const card = await screen.findByRole('region', { name: 'Default for new clients' })
  await user.type(within(card).getByRole('combobox', { name: 'Default scopes' }), 'notes')
  await user.click(screen.getByRole('option', { name: 'notes' }))
  await user.click(within(card).getByRole('button', { name: 'Save defaults' }))

  await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ mcp_client_default_scopes: ['read', 'notes'] }))
})

it('shows operator-set default scopes without controls', async () => {
  hasScope.mockReturnValue(true)
  list.mockResolvedValue([])
  getSettings.mockResolvedValue(settingsWith(defaultScopes({ value: ['read', 'write'], source: 'env', locked: true })))
  renderWithUser(<McpClientsPage />)

  const card = await screen.findByRole('region', { name: 'Default for new clients' })
  expect(within(card).getByText('set by the operator')).toBeInTheDocument()
  expect(within(card).getByText(/read, write\. Set by the operator in the environment \(MCP_CLIENT_DEFAULT_SCOPES\)/)).toBeInTheDocument()
  expect(within(card).queryByRole('button')).toBeNull()
})

it('neither shows nor loads the default scopes for a non-admin', async () => {
  list.mockResolvedValue([])
  renderWithUser(<McpClientsPage />)

  expect(await screen.findByText('No MCP clients have connected yet')).toBeInTheDocument()
  expect(screen.queryByRole('region', { name: 'Default for new clients' })).toBeNull()
  expect(getSettings).not.toHaveBeenCalled()
})
