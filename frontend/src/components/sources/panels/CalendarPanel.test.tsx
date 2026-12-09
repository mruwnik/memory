import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter, mockFetchRoutes, setAuthCookies, clearCookies } from '@/test/utils'
import { CalendarPanel } from './CalendarPanel'
import { resetUserTimezone } from '@/utils/timezones'

const authMe = { json: { user_id: 1, name: 'A', email: 'a@b.c', user_type: 'human', scopes: ['*'] } }

const caldavAccount = {
  llm_key: { choice: 'default', key_id: null, label: 'personal', provider: 'anthropic', paid_by_you: true, runs: true, can_choose_default: true },
  id: 2,
  name: 'My CalDAV',
  calendar_type: 'caldav',
  caldav_url: 'https://dav.example.com/cal/',
  caldav_username: 'me',
  google_account_id: null,
  google_account: null,
  calendar_ids: [],
  tags: [],
  check_interval: 15,
  days_back: 30,
  sync_future_days: 90,
  last_sync_at: null,
  sync_error: null,
  sync_failing_since: null,
  active: true,
  created_at: '',
  updated_at: '',
  project_id: null,
  sensitivity: 'basic',
}

const gmailAccount = { id: 9, name: 'GA', email: 'cal@gmail.com', active: true, last_sync_at: null, sync_error: null, sync_failing_since: null, folders: [] }

// mcp content maps via JSON.parse then hooks take [0]
const mcp = (payload: unknown) => ({
  json: { jsonrpc: '2.0', id: 1, result: { content: [{ text: JSON.stringify(payload) }] } },
})

const routes = (accounts: unknown[] = [], events: unknown[] = []) => ({
  '/calendar-accounts': { json: accounts },
  '/google-drive/accounts': { json: [gmailAccount] },
  '/mcp/projects_list_all': mcp({ projects: [], count: 0 }),
  '/mcp/organizer_upcoming': mcp({ events }),
  '/auth/me': authMe,
  __default: { json: {} },
})

const denied = (tool: string) => ({
  json: { jsonrpc: '2.0', id: 1, result: { isError: true, content: [{ text: `Access denied: ${tool}` }] } },
})

const field = (container: HTMLElement, labelText: string | RegExp): HTMLElement => {
  const label = within(container).getByText(labelText, { selector: 'label' })
  const control = (label.parentElement as HTMLElement).querySelector('input, select, textarea')
  if (!control) throw new Error(`No control for ${labelText}`)
  return control as HTMLElement
}

beforeEach(() => {
  clearCookies()
  setAuthCookies()
})

describe('CalendarPanel load states', () => {
  it('shows the empty state when no calendar accounts exist', async () => {
    mockFetchRoutes(routes([]))
    renderWithRouter(<CalendarPanel />)
    expect(screen.getByText('Loading...')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByText('No calendar accounts configured')).toBeInTheDocument())
  })

  it('renders a CalDAV account with its server url', async () => {
    mockFetchRoutes(routes([caldavAccount]))
    renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('My CalDAV')).toBeInTheDocument())
    expect(screen.getByText('CalDAV: https://dav.example.com/cal/')).toBeInTheDocument()
    expect(screen.getByText('No events found in the last 30 or next 90 days')).toBeInTheDocument()
  })

  it.each(['organizer_upcoming', 'projects_list_all'])('lists accounts and offers adding one when %s is refused', async tool => {
    mockFetchRoutes({ ...routes([caldavAccount]), [`/mcp/${tool}`]: denied(tool) })
    renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('My CalDAV')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Add calendar' })).toBeInTheDocument()
  })

  it('shows a failed project load rather than offering no projects', async () => {
    mockFetchRoutes({ ...routes([caldavAccount]), '/mcp/projects_list_all': { status: 500, json: {} } })
    renderWithRouter(<CalendarPanel />)
    expect(await screen.findByText(/projects_list_all failed \(500\)/)).toBeInTheDocument()
  })

  it('renders an error state when the list fetch fails', async () => {
    mockFetchRoutes({ ...routes([]), '/calendar-accounts': { status: 500, json: {} } })
    renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText(/Failed to fetch calendar accounts/)).toBeInTheDocument())
  })

  it('groups events under a collapsible calendar and expands on click', async () => {
    const event = {
      id: 11,
      event_title: 'Standup',
      start_time: '2030-01-01T09:00:00Z',
      end_time: null,
      all_day: false,
      location: 'Zoom',
      calendar_name: 'Work',
      recurrence_rule: null,
      calendar_account_id: 2,
      attendees: null,
      meeting_link: null,
    }
    mockFetchRoutes(routes([caldavAccount], [event]))
    const { user } = renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('My CalDAV')).toBeInTheDocument())
    const calendarToggle = await screen.findByText('Work')
    expect(screen.getByText('Standup')).not.toBeVisible()
    await user.click(calendarToggle)
    await waitFor(() => expect(screen.getByText('Standup')).toBeVisible())
    expect(screen.getByText('Zoom')).toBeInTheDocument()
  })
})

it('says when the event preview was cut, rather than that an account has no events', async () => {
  const events = Array.from({ length: 500 }, (_, i) => ({
    id: i, event_title: `Event ${i}`, start_time: '2030-01-01T09:00:00Z', end_time: null, all_day: false, location: null,
    calendar_name: 'Busy', recurrence_rule: null, calendar_account_id: 3, attendees: null, meeting_link: null,
  }))
  mockFetchRoutes(routes([caldavAccount], events))
  renderWithRouter(<CalendarPanel />)
  expect(await screen.findByText(/Showing the first 500 events/)).toBeInTheDocument()
  expect(screen.getByText(/None of the first 500 events/)).toBeInTheDocument()
  expect(screen.queryByText(/No events found/)).not.toBeInTheDocument()
})

describe('CalendarPanel event dates', () => {
  afterEach(() => resetUserTimezone())

  it('shows an all-day event on its own date west of UTC', async () => {
    const holiday = {
      id: 12,
      event_title: 'Holiday',
      start_time: '2030-12-25T00:00:00+00:00',
      end_time: '2030-12-26T00:00:00+00:00',
      all_day: true,
      location: null,
      calendar_name: 'Work',
      recurrence_rule: null,
      calendar_account_id: 2,
      attendees: null,
      meeting_link: null,
    }
    mockFetchRoutes({
      ...routes([caldavAccount], [holiday]),
      '/auth/me': { json: { ...authMe.json, timezone: 'America/New_York' } },
    })
    const { user } = renderWithRouter(<CalendarPanel />)
    await user.click(await screen.findByText('Work'))

    expect(await screen.findByText(/Dec 25, 2030/)).toBeInTheDocument()
    expect(screen.queryByText(/Dec 24, 2030/)).not.toBeInTheDocument()
  })
})

describe('CalendarPanel create flow', () => {
  it('submits a caldav create with credentials', async () => {
    const mock = mockFetchRoutes(routes([]))
    const { user } = renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('No calendar accounts configured')).toBeInTheDocument())
    await user.click(screen.getAllByRole('button', { name: 'Add calendar' })[0])
    const dialog = await screen.findByRole('dialog')
    await user.type(field(dialog, 'Name'), 'Home')
    await user.type(field(dialog, 'CalDAV server URL'), 'https://dav.home/cal/')
    await user.type(field(dialog, 'Username'), 'homeuser')
    await user.type(field(dialog, /Password/), 'pw')
    await user.clear(field(dialog, 'Look back (days)'))
    await user.type(field(dialog, 'Look back (days)'), '0')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      const post = mock.mock.calls.find(
        ([url, init]) => String(url).endsWith('/calendar-accounts') && (init as RequestInit)?.method === 'POST',
      )
      expect(post).toBeTruthy()
    })
    const post = mock.mock.calls.find(
      ([url, init]) => String(url).endsWith('/calendar-accounts') && (init as RequestInit)?.method === 'POST',
    )!
    expect(JSON.parse((post[1] as RequestInit).body as string)).toMatchObject({
      name: 'Home',
      calendar_type: 'caldav',
      caldav_url: 'https://dav.home/cal/',
      caldav_username: 'homeuser',
      caldav_password: 'pw',
      days_back: 0,
    })
  })

  it('shows the google account selector and requires a choice for google type', async () => {
    mockFetchRoutes(routes([]))
    const { user } = renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('No calendar accounts configured')).toBeInTheDocument())
    await user.click(screen.getAllByRole('button', { name: 'Add calendar' })[0])
    const dialog = await screen.findByRole('dialog')
    await user.selectOptions(field(dialog, 'Calendar type'), 'google')
    expect(within(dialog).getByText('cal@gmail.com')).toBeInTheDocument()
  })

  it('points to where Google accounts are connected, and cannot save without one', async () => {
    mockFetchRoutes({ ...routes([]), '/google-drive/accounts': { json: [] } })
    const { user } = renderWithRouter(<CalendarPanel />)
    await user.click((await screen.findAllByRole('button', { name: 'Add calendar' }))[0])
    const dialog = await screen.findByRole('dialog')
    await user.selectOptions(field(dialog, 'Calendar type'), 'google')
    expect(within(dialog).getByRole('link', { name: /Connect a Google account/ })).toHaveAttribute('href', '/sources')
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled()
  })
})

describe('CalendarPanel mutate flows', () => {
  it('keeps the list when a reload after an action fails', async () => {
    const table: Record<string, { status?: number; json: unknown }> = { '/calendar-accounts/2': { json: {} }, ...routes([caldavAccount]) }
    mockFetchRoutes(table)
    const { user } = renderWithRouter(<CalendarPanel />)
    await screen.findByText('My CalDAV')
    table['/calendar-accounts'] = { status: 500, json: { detail: 'db down' } }

    await user.click(screen.getByRole('button', { name: 'Pause' }))

    expect(await screen.findByText(/Couldn't refresh the calendar accounts/)).toBeInTheDocument()
    expect(screen.getByText('My CalDAV')).toBeInTheDocument()
  })

  it('clears the project by sending null', async () => {
    const fetchMock = mockFetchRoutes({
      ...routes([{ ...caldavAccount, project_id: 7 }]),
      '/mcp/projects_list_all': mcp({ projects: [{ id: 7, title: 'Acme' }], count: 1 }),
    })
    const { user } = renderWithRouter(<CalendarPanel />, { modules: new Set(['teams']) })
    await waitFor(() => expect(screen.getByText('My CalDAV')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(field(dialog, 'Project')).getByRole('option', { name: /Acme/ })).toBeInTheDocument())
    await user.selectOptions(field(dialog, 'Project'), '')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(
        ([url, init]) => String(url).includes('/calendar-accounts/2') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toHaveProperty('project_id', null)
    })
  })

  it('pauses an account with a PATCH', async () => {
    const mock = mockFetchRoutes(routes([caldavAccount]))
    const { user } = renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('My CalDAV')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Pause' }))
    await waitFor(() => {
      const patch = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/calendar-accounts/2') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(patch).toBeTruthy()
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toEqual({ active: false })
    })
  })

  it('deletes the account after confirming', async () => {
    const mock = mockFetchRoutes(routes([caldavAccount]))
    const { user } = renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('My CalDAV')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }))
    await waitFor(() => {
      const del = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/calendar-accounts/2') && (init as RequestInit)?.method === 'DELETE',
      )
      expect(del).toBeTruthy()
    })
  })

  it('triggers a sync POST', async () => {
    const mock = mockFetchRoutes(routes([caldavAccount]))
    const { user } = renderWithRouter(<CalendarPanel />)
    await waitFor(() => expect(screen.getByText('My CalDAV')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Sync' }))
    await waitFor(() => {
      const sync = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/calendar-accounts/2/sync') && (init as RequestInit)?.method === 'POST',
      )
      expect(sync).toBeTruthy()
    })
  })
})
