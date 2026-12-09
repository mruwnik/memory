import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import {
  render,
  screen,
  waitFor,
  userEvent,
  setAuthCookies,
  clearCookies,
  mcpToolFromRequest,
  mockFetch,
  mockResponse,
  fireEvent,
  within,
} from '@/test/utils'
import PollEdit from './PollEdit'
import type { Poll } from '@/hooks/usePolls'
import { mcpEnvelopeJson } from '@/hooks/mcpEnvelope.testhelper'

function makePoll(overrides: Partial<Poll> = {}): Poll {
  return {
    id: 42,
    slug: 'edit-me',
    title: 'Editable Poll',
    description: 'Some description',
    status: 'open',
    datetime_start: '2024-01-15T09:00:00.000Z',
    datetime_end: '2024-01-15T17:00:00.000Z',
    slot_duration_minutes: 30,
    window_timezone: null,
    window_start_hour: null,
    window_end_hour: null,
    response_count: 0,
    created_at: '2024-01-01T00:00:00.000Z',
    closes_at: null,
    finalized_at: null,
    finalized_time: null,
    ...overrides,
  }
}

interface EditMocks {
  loadResult?: Poll | Error
  updateResult?: unknown | Error
}

function mockEdit({ loadResult = makePoll(), updateResult = {} }: EditMocks = {}) {
  return mockFetch(async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    if (url.includes('/auth/me')) {
      return mockResponse({ json: { user_id: 1, scopes: ['*'] } })
    }
    if (mcpToolFromRequest(input, init) === 'polling_upsert_poll') {
      if (updateResult instanceof Error) {
        return mockResponse({ status: 500, json: { detail: updateResult.message } })
      }
      return mockResponse({ json: mcpEnvelopeJson(updateResult) })
    }
    // Public load: GET /polls/respond/:slug
    if (url.includes('/polls/respond/')) {
      if (loadResult instanceof Error) {
        return mockResponse({
          status: 404,
          json: { detail: loadResult.message },
          headers: { 'content-type': 'application/json' },
        })
      }
      return mockResponse({
        json: loadResult,
        headers: { 'content-type': 'application/json' },
      })
    }
    return mockResponse({ status: 404, json: { detail: 'not found' } })
  })
}

function renderEdit(slug = 'edit-me') {
  const user = userEvent.setup()
  render(
    <MemoryRouter initialEntries={[`/polls/edit/${slug}`]}>
      <Routes>
        <Route path="/polls/edit/:slug" element={<PollEdit />} />
        <Route path="/polls/results/:slug" element={<div>Results page</div>} />
        <Route path="/polls" element={<div>Polls list</div>} />
      </Routes>
    </MemoryRouter>,
  )
  return { user }
}

beforeEach(() => {
  setAuthCookies()
})

afterEach(() => {
  clearCookies()
})

describe('PollEdit - loading and error states', () => {
  it('shows a loading message before the poll resolves', () => {
    mockEdit()
    renderEdit()
    expect(screen.getByText('Loading poll...')).toBeInTheDocument()
  })

  it('shows an error and a back link when loading fails', async () => {
    mockEdit({ loadResult: new Error('Poll vanished') })
    renderEdit()
    expect(await screen.findByText('Poll vanished')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Polls' })).toHaveAttribute(
      'href',
      '/polls',
    )
  })
})

describe('PollEdit - populated form', () => {
  it('prefills the form with the loaded poll values', async () => {
    mockEdit({
      loadResult: makePoll({
        title: 'My Meeting',
        description: 'Agenda',
        datetime_start: '2024-01-15T01:00:00.000Z',
        datetime_end: '2024-01-17T06:00:00.000Z',
        window_timezone: 'Asia/Tokyo',
        window_start_hour: 10,
        window_end_hour: 15,
      }),
    })
    renderEdit()
    expect(await screen.findByDisplayValue('My Meeting')).toBeInTheDocument()
    expect(screen.getByDisplayValue('Agenda')).toBeInTheDocument()
    expect(screen.getByLabelText('Timezone')).toHaveValue('Asia/Tokyo')
    expect(screen.getByDisplayValue('2024-01-17')).toBeInTheDocument()
    expect(screen.getByDisplayValue('10:00 AM')).toBeInTheDocument()
    expect(screen.getByDisplayValue('3:00 PM')).toBeInTheDocument()
  })

  it('renders the status selector reflecting the current status', async () => {
    mockEdit({ loadResult: makePoll({ status: 'closed' }) })
    renderEdit()
    await screen.findByDisplayValue('Editable Poll')
    expect(screen.getByLabelText('Status')).toHaveValue('closed')
    expect(
      screen.getByText('No new responses allowed, but not finalized yet'),
    ).toBeInTheDocument()
  })

  it.each([
    ['open', ['open', 'closed']],
    ['finalized', ['open', 'closed', 'finalized']],
  ])('offers finalizing only via the results page (status %s)', async (status, values) => {
    mockEdit({ loadResult: makePoll({ status: status as 'open' }) })
    renderEdit()
    await screen.findByDisplayValue('Editable Poll')
    expect(within(screen.getByLabelText('Status')).getAllByRole('option').map(o => (o as HTMLOptionElement).value)).toEqual(values)
  })

  it('flags an end hour before the start hour and blocks save', async () => {
    mockEdit()
    renderEdit()
    await screen.findByDisplayValue('Editable Poll')
    fireEvent.change(screen.getByLabelText('End hour'), { target: { value: '1' } })
    expect(screen.getByLabelText('End hour')).toHaveAccessibleDescription('End hour must be after the start hour')
    expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled()
  })

  it('enables the slot duration selector when there are no responses', async () => {
    mockEdit({ loadResult: makePoll({ response_count: 0 }) })
    renderEdit()
    await screen.findByDisplayValue('Editable Poll')
    expect(screen.getByLabelText('Time slot duration')).toBeEnabled()
  })

  it('disables the slot duration selector when responses exist', async () => {
    mockEdit({ loadResult: makePoll({ response_count: 3 }) })
    renderEdit()
    await screen.findByDisplayValue('Editable Poll')
    expect(screen.getByLabelText('Time slot duration')).toBeDisabled()
    expect(
      screen.getByText('Cannot change slot duration when responses exist'),
    ).toBeInTheDocument()
  })
})

describe('PollEdit - submission', () => {
  it('updates the poll and navigates to results on success', async () => {
    mockEdit({ loadResult: makePoll(), updateResult: { id: 42, slug: 'edit-me' } })
    const { user } = renderEdit()
    const title = await screen.findByDisplayValue('Editable Poll')
    await user.clear(title)
    await user.type(title, 'Renamed Poll')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    expect(await screen.findByText('Results page')).toBeInTheDocument()
  })

  it('sends the updated title, cleared description and poll_id to the upsert call', async () => {
    const fetchMock = mockEdit({ updateResult: { id: 42 } })
    const { user } = renderEdit()
    const title = await screen.findByDisplayValue('Editable Poll')
    await user.clear(title)
    await user.type(title, 'Patched Title')
    await user.clear(screen.getByDisplayValue('Some description'))
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([u, init]) => mcpToolFromRequest(u, init) === 'polling_upsert_poll',
      )
      expect(call).toBeTruthy()
      const body = String(call?.[1]?.body)
      expect(body).toContain('Patched Title')
      expect(body).toContain('"description":""')
      expect(body).toContain('"poll_id":42')
    })
  })

  const sentStatus = (fetchMock: ReturnType<typeof mockEdit>) => {
    const call = fetchMock.mock.calls.find(([u, init]) => mcpToolFromRequest(u, init) === 'polling_upsert_poll')
    return call && JSON.parse(String(call[1]?.body)).params.arguments
  }

  // Resending "finalized" would let a routine edit move the chosen meeting time.
  it.each(['open', 'finalized', 'cancelled'])('leaves an unchanged status (%s) out of the save', async (loaded) => {
    const fetchMock = mockEdit({
      loadResult: makePoll({ status: loaded as 'open', finalized_time: '2024-01-15T15:00:00.000Z' }),
      updateResult: { id: 42 },
    })
    const { user } = renderEdit()
    await user.type(await screen.findByDisplayValue('Editable Poll'), '!')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() => expect(sentStatus(fetchMock)).toBeTruthy())
    expect(sentStatus(fetchMock)).not.toHaveProperty('status')
  })

  // A window ending on a month's last day east of UTC is where a resend used to move it.
  const monthEndPoll = () =>
    makePoll({
      datetime_start: '2026-01-31T00:00:00.000Z',
      datetime_end: '2026-01-31T08:00:00.000Z',
      window_timezone: 'Asia/Tokyo',
      window_start_hour: 9,
      window_end_hour: 17,
    })

  // Without a daily window, the form shows its start and end hours; saving them would impose one.
  it.each([
    ['a daily window', monthEndPoll],
    ['no daily window', () => makePoll()],
  ])('leaves the window out of a save that did not change it, for a poll with %s', async (_, poll) => {
    const fetchMock = mockEdit({ loadResult: poll(), updateResult: { id: 42 } })
    const { user } = renderEdit()
    await user.type(await screen.findByDisplayValue('Editable Poll'), '!')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() => expect(sentStatus(fetchMock)).toBeTruthy())
    expect(Object.keys(sentStatus(fetchMock)).filter(key => /^(datetime|window)_/.test(key))).toEqual([])
  })

  // 8 days of 8 hours in 15-minute slots: 256, over the cap, as a poll made before it or through the MCP tool can be.
  const oversizedPoll = () =>
    makePoll({
      datetime_start: '2024-01-15T09:00:00.000Z',
      datetime_end: '2024-01-22T17:00:00.000Z',
      window_timezone: 'UTC',
      window_start_hour: 9,
      window_end_hour: 17,
      slot_duration_minutes: 15,
    })

  it('saves a title change to a poll over the slot cap, leaving the grid out', async () => {
    const fetchMock = mockEdit({ loadResult: oversizedPoll(), updateResult: { id: 42 } })
    const { user } = renderEdit()
    await user.type(await screen.findByDisplayValue('Editable Poll'), '!')
    expect(screen.getByLabelText('Time slot duration')).not.toHaveAccessibleDescription(/time slots/)
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() => expect(sentStatus(fetchMock)).toBeTruthy())
    expect(sentStatus(fetchMock)).not.toHaveProperty('slot_duration')
  })

  it.each([
    ['End hour', '18'],
    ['Start hour', '8'],
  ])('blocks a %s change that leaves the poll over the slot cap', async (label, value) => {
    mockEdit({ loadResult: oversizedPoll() })
    const { user } = renderEdit()
    await user.selectOptions(await screen.findByLabelText(label), value)
    expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled()
  })

  it('sends the whole window once an hour changes', async () => {
    const fetchMock = mockEdit({ loadResult: monthEndPoll(), updateResult: { id: 42 } })
    const { user } = renderEdit()
    await user.selectOptions(await screen.findByLabelText('End hour'), '18')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(sentStatus(fetchMock)).toMatchObject({
        datetime_start: '2026-01-31T00:00:00.000Z',
        datetime_end: '2026-01-31T09:00:00.000Z',
        window_end_hour: 18,
      }),
    )
  })

  it('sends a status the owner picked', async () => {
    const fetchMock = mockEdit({ updateResult: { id: 42 } })
    const { user } = renderEdit()
    await user.selectOptions(await screen.findByLabelText('Status'), 'closed')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() => expect(sentStatus(fetchMock)).toMatchObject({ status: 'closed' }))
  })

  it('shows an error banner and stays on the form when update fails', async () => {
    mockEdit({ updateResult: new Error('update rejected') })
    const { user } = renderEdit()
    await screen.findByDisplayValue('Editable Poll')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    expect(
      await screen.findByText(/MCP polling_upsert_poll failed|update rejected/),
    ).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Edit poll' })).toBeInTheDocument()
  })

  it('disables save when the title is cleared', async () => {
    mockEdit()
    const { user } = renderEdit()
    const title = await screen.findByDisplayValue('Editable Poll')
    await user.clear(title)
    expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled()
  })
})

describe('PollEdit - cancel', () => {
  it('navigates to the results page when cancel is clicked', async () => {
    mockEdit()
    const { user } = renderEdit()
    await screen.findByDisplayValue('Editable Poll')
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(await screen.findByText('Results page')).toBeInTheDocument()
  })
})
