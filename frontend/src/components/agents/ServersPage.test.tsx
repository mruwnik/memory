import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderWithRouter, screen, waitFor, within } from '@/test/utils'
import { ServersPage } from './index'

const listServers = vi.fn()
const upsertServer = vi.fn()

vi.mock('@/hooks/useAgents', async (orig) => ({
  ...(await orig<typeof import('@/hooks/useAgents')>()),
  useAgents: () => ({ listServers, upsertServer }),
}))

beforeEach(() => {
  listServers.mockReset()
  upsertServer.mockReset()
})

describe('ServersPage', () => {
  it('shows the empty state', async () => {
    listServers.mockResolvedValue([])
    renderWithRouter(<ServersPage />)
    await waitFor(() => expect(screen.getByText('No MCP servers yet')).toBeInTheDocument())
  })

  it('lists servers with status, host and tool count', async () => {
    listServers.mockResolvedValue([
      { id: 4, name: 'raspberry', url: 'http://192.168.1.20:8080/mcp', auth_type: 'none', status: 'needs_reauth', tools: [{}, {}], tools_refreshed_at: null },
    ])
    renderWithRouter(<ServersPage />)
    await waitFor(() => expect(screen.getByRole('link', { name: 'raspberry' })).toHaveAttribute('href', '/agents/servers/4'))
    expect(screen.getByText('192.168.1.20:8080')).toBeInTheDocument()
    expect(screen.getByText('Needs re-auth')).toBeInTheDocument()
    expect(screen.getByText('2 tools')).toBeInTheDocument()
  })

  it('retries a failed first connect on the server it created instead of creating another', async () => {
    listServers.mockResolvedValue([])
    upsertServer
      .mockResolvedValueOnce({ server: { id: 9 }, error: 'Unauthorized' })
      .mockResolvedValueOnce({ server: { id: 9 } })
    const { user } = renderWithRouter(<ServersPage />)
    await user.click((await screen.findAllByRole('button', { name: 'Add server' }))[0])
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByRole('textbox', { name: 'URL' }), 'https://mcp.example.com/mcp')
    await user.click(within(dialog).getByRole('button', { name: 'Add server' }))
    expect(await within(dialog).findByText('Unauthorized')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'Add server' }))

    await waitFor(() => expect(upsertServer).toHaveBeenCalledTimes(2))
    expect(upsertServer.mock.calls[0][0].serverId).toBeUndefined()
    expect(upsertServer.mock.calls[1][0].serverId).toBe(9)
  })
})
