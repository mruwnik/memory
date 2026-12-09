import { describe, it, expect, vi, beforeEach } from 'vitest'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { act, render, screen, userEvent, waitFor } from '@/test/utils'
import ServerDetail from './ServerDetail'

const listServers = vi.fn()
const authorizeServer = vi.fn()

vi.mock('@/hooks/useAgents', async (orig) => ({
  ...(await orig<typeof import('@/hooks/useAgents')>()),
  useAgents: () => ({ listServers, authorizeServer }),
}))

const server = (status: string) => ({
  id: 4, name: 'raspberry', url: 'https://mcp.example.com/mcp', transport: 'streamable_http', auth_type: 'oauth',
  status, status_detail: null, has_token: false, tools: [], tools_refreshed_at: null,
})

const renderDetail = () => {
  const user = userEvent.setup()
  render(
    <MemoryRouter initialEntries={['/agents/servers/4']}>
      <Routes><Route path="/agents/servers/:id" element={<ServerDetail />} /></Routes>
    </MemoryRouter>,
  )
  return user
}

beforeEach(() => {
  vi.restoreAllMocks()
  listServers.mockReset().mockResolvedValue([server('needs_reauth')])
  authorizeServer.mockReset().mockResolvedValue('https://auth.example.com/authorize?x=1')
})

describe('ServerDetail re-authorize', () => {
  it('offers the authorization page as a link when the browser blocks the tab', async () => {
    vi.spyOn(window, 'open').mockReturnValue(null)
    const user = renderDetail()

    await user.click(await screen.findByRole('button', { name: 'Re-authorize' }))

    expect(await screen.findByRole('link', { name: /Open the authorization page/ })).toHaveAttribute('href', 'https://auth.example.com/authorize?x=1')
    expect(screen.queryByText(/tab that just opened/)).not.toBeInTheDocument()
  })

  it('opens the tab during the click and shows the new status once the user comes back', async () => {
    const popup = { closed: false, opener: window, location: { href: '' }, close: vi.fn() }
    const open = vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window)
    const user = renderDetail()

    await user.click(await screen.findByRole('button', { name: 'Re-authorize' }))
    await waitFor(() => expect(popup.location.href).toBe('https://auth.example.com/authorize?x=1'))
    expect(open).toHaveBeenCalledWith('', '_blank', '')
    expect(popup.opener).toBeNull()
    expect(screen.getByText(/tab that just opened/)).toBeInTheDocument()

    listServers.mockResolvedValue([server('connected')])
    await act(async () => { window.dispatchEvent(new Event('focus')) })

    expect(await screen.findByText('Connected.')).toBeInTheDocument()
    expect(screen.queryByText(/tab that just opened/)).not.toBeInTheDocument()
  })
})

describe('ServerDetail delete', () => {
  it('says what deleting the server does', async () => {
    const user = renderDetail()
    await user.click(await screen.findByRole('button', { name: 'Delete' }))
    expect(screen.getByRole('dialog')).toHaveTextContent(/sign-in is revoked.*Agents that still use it must drop it first/)
  })
})
