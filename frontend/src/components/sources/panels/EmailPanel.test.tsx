import { describe, it, expect, beforeEach } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter, mockFetchRoutes, setAuthCookies, clearCookies } from '@/test/utils'
import { EmailPanel, defaultSyncFolders } from './EmailPanel'
import { mcpCallsTo } from '@/hooks/mcpEnvelope.testhelper'
import type { ImapFolder } from '@/hooks/useSources'

const imapAccount = {
  llm_key: { choice: 'default', key_id: null, label: 'personal', provider: 'anthropic', paid_by_you: true, runs: true, can_choose_default: true },
  id: 1,
  name: 'Work IMAP',
  email_address: 'work@example.com',
  account_type: 'imap',
  imap_server: 'imap.example.com',
  imap_port: 993,
  username: 'work',
  use_ssl: true,
  smtp_server: null,
  smtp_port: null,
  google_account_id: null,
  folders: ['INBOX', 'Sent'],
  tags: ['job'],
  last_sync_at: null,
  sync_error: null,
  sync_failing_since: null,
  active: true,
  send_enabled: true,
  created_at: '',
  updated_at: '',
  project_id: null,
  sensitivity: 'basic',
}

const gmailAccount = { id: 5, name: 'Gmail Bob', email: 'bob@gmail.com', active: true, last_sync_at: null, sync_error: null, sync_failing_since: null, folders: [] }

const baseRoutes = (emailAccounts: unknown[] = []) => ({
  '/email-accounts': { json: emailAccounts },
  '/google-drive/accounts': { json: [gmailAccount] },
  '/mcp/projects_list_all': { json: { jsonrpc: '2.0', id: 1, result: { content: [{ text: JSON.stringify({ projects: [], count: 0 }) }] } } },
  __default: { json: [] },
})

// Form labels are plain <label> elements (not htmlFor-associated) sitting in a
// formGroup div alongside their control, so resolve the control via the label's
// parent rather than getByLabelText.
const field = (container: HTMLElement, labelText: string | RegExp): HTMLElement => {
  const label = within(container).getByText(labelText, { selector: 'label' })
  const group = label.parentElement as HTMLElement
  const control = group.querySelector('input, select, textarea')
  if (!control) throw new Error(`No control for label ${labelText}`)
  return control as HTMLElement
}

beforeEach(() => {
  clearCookies()
  setAuthCookies()
})

describe('EmailPanel load states', () => {
  it('shows loading then the empty state when no accounts', async () => {
    mockFetchRoutes(baseRoutes([]))
    renderWithRouter(<EmailPanel />)
    expect(screen.getByText('Loading...')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByText('No email accounts configured')).toBeInTheDocument())
  })

  it('renders an error state with retry when the list fetch fails', async () => {
    const fetchMock = mockFetchRoutes({ ...baseRoutes([]), '/email-accounts': { status: 500, json: {} } })
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText(/Failed to fetch email accounts/)).toBeInTheDocument())
    const callsBefore = fetchMock.mock.calls.length
    await user.click(screen.getByText('Retry'))
    await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(callsBefore))
  })

  it('renders a populated account with imap server detail', async () => {
    mockFetchRoutes(baseRoutes([imapAccount]))
    renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    expect(screen.getByText('work@example.com')).toBeInTheDocument()
    expect(screen.getByText('imap.example.com:993')).toBeInTheDocument()
    expect(screen.getByText('Folders: INBOX, Sent')).toBeInTheDocument()
  })

  it('shows a sync error banner when present', async () => {
    mockFetchRoutes(baseRoutes([{ ...imapAccount, sync_error: 'auth failed' }]))
    renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Sync failing: auth failed')).toBeInTheDocument())
  })
})

describe('EmailPanel project field', () => {
  it.each([
    ['on', new Set(['teams']), 1],
    ['off', new Set<string>(), 0],
  ])('while teams is %s', async (_state, modules, count) => {
    const fetchMock = mockFetchRoutes(baseRoutes([]))
    const { user } = renderWithRouter(<EmailPanel />, { modules })
    await waitFor(() => expect(screen.getByText('No email accounts configured')).toBeInTheDocument())

    await user.click(screen.getByRole('button', { name: 'Add account' }))
    const dialog = await screen.findByRole('dialog')

    expect(within(dialog).queryAllByText('Project', { selector: 'label' })).toHaveLength(count)
    expect(within(dialog).getByText('Sensitivity', { selector: 'label' })).toBeInTheDocument()
    expect(mcpCallsTo(fetchMock, 'projects_list_all')).toHaveLength(count)
  })
})

describe('EmailPanel without the projects scope', () => {
  it('lists accounts and offers adding one when projects_list_all is refused', async () => {
    mockFetchRoutes({
      ...baseRoutes([imapAccount]),
      '/mcp/projects_list_all': { json: { jsonrpc: '2.0', id: 1, result: { isError: true, content: [{ text: 'Access denied: projects_list_all' }] } } },
    })
    renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Add account' })).toBeInTheDocument()
  })
})

describe('EmailPanel create flow', () => {
  it('submits an IMAP account create with the entered fields', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([]))
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('No email accounts configured')).toBeInTheDocument())

    await user.click(screen.getByRole('button', { name: 'Add account' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(field(dialog, 'Name'), 'My Mail')
    await user.type(field(dialog, 'Email address'), 'me@example.com')
    await user.type(field(dialog, 'IMAP server'), 'imap.host.com')
    await user.type(field(dialog, 'Username'), 'meuser')
    await user.type(field(dialog, /Password/), 'secret')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))

    await waitFor(() => {
      const post = fetchMock.mock.calls.find(
        ([url, init]) => String(url).endsWith('/email-accounts') && (init as RequestInit)?.method === 'POST',
      )
      expect(post).toBeTruthy()
    })
    const post = fetchMock.mock.calls.find(
      ([url, init]) => String(url).endsWith('/email-accounts') && (init as RequestInit)?.method === 'POST',
    )!
    const body = JSON.parse((post[1] as RequestInit).body as string)
    expect(body).toMatchObject({
      name: 'My Mail',
      email_address: 'me@example.com',
      account_type: 'imap',
      imap_server: 'imap.host.com',
      username: 'meuser',
      password: 'secret',
      use_ssl: true,
      send_enabled: false,
    })
  })

  it('surfaces the server error message inside the form on create failure', async () => {
    mockFetchRoutes({
      ...baseRoutes([]),
      '/email-accounts': { status: 400, json: { detail: 'duplicate account' } },
    })
    // first GET returns 400 -> panel error, so instead make GET ok but POST fail.
    const fetchMock = mockFetchRoutes({
      ...baseRoutes([]),
      __default: { json: [] },
    })
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input)
      const method = (init as RequestInit)?.method ?? 'GET'
      if (url.includes('/email-accounts') && method === 'POST') {
        return { ok: false, status: 400, json: async () => ({ detail: 'duplicate account' }), text: async () => '' } as unknown as Response
      }
      if (url.includes('/email-accounts')) return { ok: true, status: 200, json: async () => [], text: async () => '[]' } as unknown as Response
      if (url.includes('/google-drive/accounts')) return { ok: true, status: 200, json: async () => [gmailAccount], text: async () => '' } as unknown as Response
      return { ok: true, status: 200, headers: new Headers(), json: async () => ({ jsonrpc: '2.0', id: 1, result: { content: [{ text: JSON.stringify([[]]) }] } }), text: async () => JSON.stringify({ jsonrpc: '2.0', id: 1, result: { content: [{ text: JSON.stringify([[]]) }] } }) } as unknown as Response
    })
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('No email accounts configured')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add account' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(field(dialog, 'Name'), 'Dup')
    await user.type(field(dialog, 'Email address'), 'd@e.com')
    await user.type(field(dialog, 'IMAP server'), 'imap.host.com')
    await user.type(field(dialog, 'Username'), 'u')
    await user.type(field(dialog, /Password/), 'p')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    expect(await screen.findByText('duplicate account')).toBeInTheDocument()
  })

  it('disables Save for gmail when no google accounts are connected', async () => {
    const fetchMock = mockFetchRoutes({ ...baseRoutes([]), '/google-drive/accounts': { json: [] } })
    void fetchMock
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('No email accounts configured')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add account' }))
    const dialog = await screen.findByRole('dialog')
    await user.selectOptions(field(dialog, 'Account type'), 'gmail')
    expect(within(dialog).getByText(/No Google accounts connected/)).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled()
  })
})

describe('EmailPanel mutate flows', () => {
  it('pauses an account with a PATCH', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([imapAccount]))
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Pause' }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(patch).toBeTruthy()
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toEqual({ active: false })
    })
  })

  it.each([
    [true, 'Sending on', false],
    [false, 'Sending off', true],
  ])('flips sending from the row (send_enabled %s)', async (sendEnabled, label, sent) => {
    const fetchMock = mockFetchRoutes(baseRoutes([{ ...imapAccount, send_enabled: sendEnabled }]))
    const { user } = renderWithRouter(<EmailPanel />)
    await user.click(await screen.findByRole('button', { name: label }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toEqual({ send_enabled: sent })
    })
  })

  it.each([
    [{ status: 409, json: { detail: 'A sync is already running' } }, 'alert', 'A sync is already running'],
    [{ json: { task_id: 't1' } }, 'status', 'Sync queued'],
  ])('reports the outcome of Sync', async (syncResponse, role, text) => {
    mockFetchRoutes({ '/email-accounts/1/sync': syncResponse, ...baseRoutes([imapAccount]) })
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Sync' }))
    expect((await screen.findByText(text)).closest('[role]')).toHaveAttribute('role', role)
  })

  it('deletes after confirming the dialog', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([imapAccount]))
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Delete' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('The mail collected from it is deleted too.')
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }))
    await waitFor(() => {
      const del = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'DELETE',
      )
      expect(del).toBeTruthy()
    })
  })

  it('does not delete when the confirm dialog is cancelled', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([imapAccount]))
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    const del = fetchMock.mock.calls.find(
      ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'DELETE',
    )
    expect(del).toBeFalsy()
  })

  it('triggers a sync POST from the Sync button', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([imapAccount]))
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Sync' }))
    await waitFor(() => {
      const sync = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1/sync') && (init as RequestInit)?.method === 'POST',
      )
      expect(sync).toBeTruthy()
    })
  })
})

describe('EmailPanel edit flow', () => {
  it('clears the project by sending null', async () => {
    const fetchMock = mockFetchRoutes({
      ...baseRoutes([{ ...imapAccount, project_id: 7 }]),
      '/mcp/projects_list_all': { json: { jsonrpc: '2.0', id: 1, result: { content: [{ text: JSON.stringify({ projects: [{ id: 7, title: 'Acme' }], count: 1 }) }] } } },
    })
    const { user } = renderWithRouter(<EmailPanel />, { modules: new Set(['teams']) })
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(field(dialog, 'Project')).getByRole('option', { name: /Acme/ })).toBeInTheDocument())
    await user.selectOptions(field(dialog, 'Project'), '')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toHaveProperty('project_id', null)
    })
  })

  it('opens edit with the account type field disabled and omits empty password', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([imapAccount]))
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    const dialog = await screen.findByRole('dialog')
    expect(field(dialog, 'Account type')).toBeDisabled()
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(patch).toBeTruthy()
      expect(JSON.parse((patch![1] as RequestInit).body as string)).not.toHaveProperty('password')
    })
  })

  it('sets the SMTP port back to 587 and clears the SMTP server', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([{ ...imapAccount, smtp_server: 'smtp.old.com', smtp_port: 465 }]))
    const { user } = renderWithRouter(<EmailPanel />)
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    const dialog = await screen.findByRole('dialog')
    await user.clear(field(dialog, /SMTP server/))
    await user.clear(field(dialog, 'SMTP port'))
    await user.type(field(dialog, 'SMTP port'), '587')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toMatchObject({ smtp_server: null, smtp_port: 587 })
    })
  })

})

describe('IMAP folders', () => {
  const imapFolders = ['INBOX', 'Archive'].map(name => ({ name, selectable: true, flags: [] }))

  it('lists the server\'s folders when editing, and keeps a saved folder the server no longer has', async () => {
    mockFetchRoutes({
      '/email-accounts/test': { json: { status: 'success', message: 'ok', folders: imapFolders } },
      ...baseRoutes([imapAccount]),
    })
    const { user } = renderWithRouter(<EmailPanel />)
    await user.click(await screen.findByRole('button', { name: 'Edit' }))
    const dialog = await screen.findByRole('dialog')

    expect(await within(dialog).findByRole('checkbox', { name: 'Archive' })).not.toBeChecked()
    expect(within(dialog).getByRole('checkbox', { name: 'INBOX' })).toBeChecked()
    expect(within(dialog).getByRole('checkbox', { name: /Sent.*not found on the server/ })).toBeChecked()
  })

  it('says a new account syncs only INBOX until a test lists its folders', async () => {
    mockFetchRoutes(baseRoutes())
    const { user } = renderWithRouter(<EmailPanel />)
    await user.click((await screen.findAllByRole('button', { name: /Add account/ }))[0])
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('group', { name: 'Folders to sync' })).toHaveTextContent(/only INBOX is synced/)
  })
})

describe('EmailPanel edit with teams off', () => {
  it('keeps the account project_id although the field is hidden', async () => {
    const fetchMock = mockFetchRoutes(baseRoutes([{ ...imapAccount, project_id: 7 }]))
    const { user } = renderWithRouter(<EmailPanel />, { modules: new Set() })
    await waitFor(() => expect(screen.getByText('Work IMAP')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/email-accounts/1') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toHaveProperty('project_id', 7)
    })
  })
})

describe('defaultSyncFolders', () => {
  const folder = (name: string, flags: string[] = [], selectable = true): ImapFolder => ({
    name,
    flags,
    selectable,
  })

  it('selects INBOX (any case) and the \\Sent-flagged folder', () => {
    const folders = [
      folder('INBOX', ['\\HasNoChildren']),
      folder('Sent', ['\\HasNoChildren', '\\Sent']),
      folder('Archive', ['\\Archive']),
      folder('logs'),
    ]
    expect(defaultSyncFolders(folders)).toEqual(['INBOX', 'Sent'])
  })

  it('matches INBOX case-insensitively and ignores a non-selectable inbox', () => {
    expect(defaultSyncFolders([folder('inbox')])).toEqual(['inbox'])
    expect(defaultSyncFolders([folder('INBOX', [], false)])).toEqual([])
  })

  it('falls back to a name match when the \\Sent flag is absent', () => {
    expect(defaultSyncFolders([folder('Sent')])).toEqual(['Sent'])
    expect(defaultSyncFolders([folder('Sent Items')])).toEqual(['Sent Items'])
    expect(defaultSyncFolders([folder('sent mail')])).toEqual(['sent mail'])
  })

  it('does not name-match a non-selectable Sent folder', () => {
    expect(defaultSyncFolders([folder('Sent', [], false)])).toEqual([])
  })

  it('returns an empty list when nothing matches', () => {
    expect(defaultSyncFolders([folder('logs'), folder('Archive', ['\\Archive'])])).toEqual([])
  })
})


describe('Gmail folders', () => {
  const email = { ...imapAccount, account_type: 'gmail', google_account_id: 5, folders: ['INBOX'] }
  const folders = ['INBOX', 'SENT', 'Projects'].map(name => ({ name, selectable: true, flags: [] }))

  it('fetches labels, preserves selection, and saves selected and deselected folders', async () => {
    const fetchMock = mockFetchRoutes({
      '/email-accounts/gmail/5/folders': { json: folders },
      ...baseRoutes([email]),
    })
    const { user } = renderWithRouter(<EmailPanel />)
    await user.click(await screen.findByRole('button', { name: 'Edit' }))
    const inbox = await screen.findByRole('checkbox', { name: 'INBOX' })
    expect(inbox).toBeChecked()
    await user.click(inbox)
    await user.click(screen.getByRole('checkbox', { name: 'Projects' }))
    await user.click(screen.getByRole('button', { name: 'Refresh folders' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh folders' })).toBeEnabled())
    expect(screen.getByRole('checkbox', { name: 'Projects' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'INBOX' })).not.toBeChecked()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(([url, init]) => String(url).endsWith('/email-accounts/1') && (init as RequestInit)?.method === 'PATCH')
      expect(patch).toBeTruthy()
      expect(JSON.parse((patch![1] as RequestInit).body as string).folders).toEqual(['Projects'])
    })
  })

  it('shows label-fetch failures with a retry control', async () => {
    mockFetchRoutes({
      '/email-accounts/gmail/5/folders': { status: 502, json: { detail: 'Could not load Gmail folders' } },
      ...baseRoutes([email]),
    })
    const { user } = renderWithRouter(<EmailPanel />)
    await user.click(await screen.findByRole('button', { name: 'Edit' }))
    expect(await screen.findByText('Could not load Gmail folders')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Refresh folders' })).toBeEnabled()
  })
})
