import { beforeEach, expect, it, vi } from 'vitest'
import { renderWithUser, screen, waitFor, within } from '@/test/utils'
import type { McpClient } from '@/hooks/useMcpClients'

const list = vi.fn()
const scopes = vi.fn()
const setScopes = vi.fn()
const remove = vi.fn()
const hasScope = vi.fn()
vi.mock('@/hooks/useMcpClients', () => ({ useMcpClients: () => ({ list, scopes, setScopes, remove }) }))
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
