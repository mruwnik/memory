import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import {
  render,
  screen,
  fireEvent,
  userEvent,
  mockFetch,
  mockFetchRoutes,
  mockResponse,
} from '@/test/utils'
import PollRespond from './PollRespond'
import type { Poll, PollResults, ExistingResponse, SlotAggregation } from '@/hooks/usePolls'

function makePoll(overrides: Partial<Poll> = {}): Poll {
  return {
    id: 1,
    slug: 'respond-me',
    title: 'Respond Poll',
    description: 'Pick your slots',
    status: 'open',
    // Single day, two hourly slots for a predictable grid.
    datetime_start: '2024-01-15T09:00:00.000Z',
    datetime_end: '2024-01-15T11:00:00.000Z',
    slot_duration_minutes: 60,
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

function makeResults(overrides: Partial<PollResults> = {}): PollResults {
  return {
    poll: makePoll(),
    response_count: 0,
    aggregated: [],
    best_slots: [],
    is_owner: false,
    ...overrides,
  }
}

interface RespondMocks {
  poll?: Poll | Error
  results?: PollResults
  existing?: ExistingResponse | Error
  submitResult?: { response_id: number; edit_token: string; status: string } | Error
  updateResult?: { status: string } | Error
}

// Route public poll endpoints by method + path. The respond endpoint has
// several sub-paths sharing the /polls/respond/<slug> prefix, so order checks
// from most specific to least.
function mockRespond({
  poll = makePoll(),
  results = makeResults(),
  existing,
  submitResult = { response_id: 5, edit_token: 'tok-123', status: 'created' },
  updateResult = { status: 'updated' },
}: RespondMocks = {}) {
  const jsonHeaders = { 'content-type': 'application/json' }
  return mockFetch(async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    const method = (init?.method || 'GET').toUpperCase()

    if (method === 'PUT' && /\/polls\/respond\/[^/]+\/\d+/.test(url)) {
      if (updateResult instanceof Error) {
        return mockResponse({ status: 400, json: { detail: updateResult.message }, headers: jsonHeaders })
      }
      return mockResponse({ json: updateResult, headers: jsonHeaders })
    }
    if (method === 'POST' && url.includes('/polls/respond/')) {
      if (submitResult instanceof Error) {
        return mockResponse({ status: 400, json: { detail: submitResult.message }, headers: jsonHeaders })
      }
      return mockResponse({ json: submitResult, headers: jsonHeaders })
    }
    if (url.includes('/results')) {
      return mockResponse({ json: results, headers: jsonHeaders })
    }
    if (url.includes('/response')) {
      if (!existing || existing instanceof Error) {
        return mockResponse({ status: 404, json: { detail: 'invalid token' }, headers: jsonHeaders })
      }
      return mockResponse({ json: existing, headers: jsonHeaders })
    }
    if (url.includes('/polls/respond/')) {
      if (poll instanceof Error) {
        return mockResponse({ status: 404, json: { detail: poll.message }, headers: jsonHeaders })
      }
      return mockResponse({ json: poll, headers: jsonHeaders })
    }
    return mockResponse({ status: 404, json: { detail: 'not found' }, headers: jsonHeaders })
  })
}

function renderRespond(entry = '/polls/respond/respond-me') {
  const user = userEvent.setup()
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/polls/respond/:slug" element={<PollRespond />} />
      </Routes>
    </MemoryRouter>,
  )
  return { user }
}

beforeEach(() => {
  localStorage.clear()
})

afterEach(() => {
  localStorage.clear()
})

describe('PollRespond - loading and error states', () => {
  it('shows a loading message before the poll resolves', () => {
    mockRespond()
    renderRespond()
    expect(screen.getByText('Loading poll...')).toBeInTheDocument()
  })

  it('shows an error banner when the poll fails to load', async () => {
    mockRespond({ poll: new Error('No such poll') })
    renderRespond()
    expect(await screen.findByText('No such poll')).toBeInTheDocument()
  })
})

describe('PollRespond - closed poll', () => {
  it('shows the closed banner for a non-open poll', async () => {
    mockRespond({ poll: makePoll({ status: 'closed' }) })
    renderRespond()
    expect(
      await screen.findByText('This poll is no longer accepting responses.'),
    ).toBeInTheDocument()
  })

  it('shows the scheduled meeting time for a finalized poll', async () => {
    mockRespond({
      poll: makePoll({ status: 'finalized', finalized_time: '2024-01-20T15:00:00.000Z' }),
    })
    renderRespond()
    expect(await screen.findByText(/Meeting scheduled for:/)).toBeInTheDocument()
  })
})

describe('PollRespond - open poll form', () => {
  it('renders the title, name field, and availability grid', async () => {
    mockRespond()
    renderRespond()
    expect(await screen.findByRole('heading', { name: 'Respond Poll' })).toBeInTheDocument()
    expect(screen.getByLabelText(/Your name/)).toBeInTheDocument()
    expect(screen.getByRole('grid', { name: 'Availability time grid' })).toBeInTheDocument()
  })

  it('disables submit until a name is entered', async () => {
    mockRespond()
    const { user } = renderRespond()
    const submit = await screen.findByRole('button', { name: 'Submit availability' })
    expect(submit).toBeDisabled()
    await user.type(screen.getByLabelText(/Your name/), 'Alice')
    expect(submit).toBeEnabled()
  })

  it('toggles the availability level buttons between available and if-needed', async () => {
    mockRespond()
    const { user } = renderRespond()
    await screen.findByRole('heading', { name: 'Respond Poll' })
    const ifNeeded = screen.getByRole('button', { name: 'If needed' })
    await user.click(ifNeeded)
    // After selecting "If needed", painting a slot marks it at level 2.
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    expect(
      await screen.findByLabelText(/9:00 AM on .*: selected as if needed/),
    ).toBeInTheDocument()
  })

  it('selecting a grid slot marks it as available', async () => {
    mockRespond()
    renderRespond()
    await screen.findByRole('heading', { name: 'Respond Poll' })
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    expect(
      await screen.findByLabelText(/9:00 AM on .*: selected as available/),
    ).toBeInTheDocument()
  })
})

describe('PollRespond - submission', () => {
  it('submits a new response and shows the success screen with an edit link', async () => {
    mockRespond()
    const { user } = renderRespond()
    await user.type(await screen.findByLabelText(/Your name/), 'Bob')
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    await user.click(screen.getByRole('button', { name: 'Submit availability' }))
    expect(await screen.findByText('Response submitted')).toBeInTheDocument()
    expect((screen.getByRole('textbox', { name: 'Edit link' }) as HTMLInputElement).value).toMatch(/\?edit=tok-123$/)
    const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined)
    await user.click(screen.getByRole('button', { name: 'Copy' }))
    expect(writeText).toHaveBeenCalledWith(expect.stringMatching(/\?edit=tok-123$/))
    expect(await screen.findByText('Link copied')).toBeInTheDocument()
  })

  it('shows a submit failure next to the submit button, below the grid', async () => {
    mockRespond({ submitResult: new Error('save failed') })
    const { user } = renderRespond()
    await user.type(await screen.findByLabelText(/Your name/), 'Carol')
    const submit = screen.getByRole('button', { name: 'Submit availability' })
    await user.click(submit)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('save failed')
    expect(screen.getByRole('grid').compareDocumentPosition(alert) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(alert.parentElement).toBe(submit.parentElement)
  })

  it('returns to the form in edit mode when clicking Edit Response from the success screen', async () => {
    mockRespond()
    const { user } = renderRespond()
    await user.type(await screen.findByLabelText(/Your name/), 'Dave')
    await user.click(screen.getByRole('button', { name: 'Submit availability' }))
    await screen.findByText('Response submitted')
    await user.click(screen.getByRole('button', { name: 'Edit response' }))
    expect(
      await screen.findByRole('button', { name: 'Update availability' }),
    ).toBeInTheDocument()
  })

  it('saving again after Edit Response updates the new response instead of creating another', async () => {
    const fetchMock = mockRespond()
    const { user } = renderRespond()
    await user.type(await screen.findByLabelText(/Your name/), 'Dave')
    await user.click(screen.getByRole('button', { name: 'Submit availability' }))
    await user.click(await screen.findByRole('button', { name: 'Edit response' }))
    await user.click(await screen.findByRole('button', { name: 'Update availability' }))
    await screen.findByText('Response submitted')

    const writes = fetchMock.mock.calls
      .filter(([, init]) => ['POST', 'PUT'].includes((init?.method || 'GET').toUpperCase()))
      .map(([input, init]) => `${init?.method} ${new URL(input.toString(), 'http://x').pathname}`)
    expect(writes).toEqual(['POST /api/polls/respond/respond-me', 'PUT /api/polls/respond/respond-me/5'])
  })

  it('does not report a failed results refresh after a save as a save error', async () => {
    mockRespond()
    const { user } = renderRespond()
    await user.type(await screen.findByLabelText(/Your name/), 'Erin')
    const headers = { 'content-type': 'application/json' }
    mockFetchRoutes({
      '/results': { status: 500, json: { detail: 'results down' }, headers },
      __default: { json: { response_id: 5, edit_token: 'tok-123', status: 'created' }, headers },
    })
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    await user.click(screen.getByRole('button', { name: 'Submit availability' }))
    await screen.findByText('Response submitted')
    await user.click(screen.getByRole('button', { name: 'Edit response' }))

    expect(await screen.findByLabelText(/Your name/)).toHaveValue('Erin')
    expect(screen.queryByText('results down')).not.toBeInTheDocument()
    expect(warn).toHaveBeenCalled()
  })
})

describe('PollRespond - edit mode via token', () => {
  const existing: ExistingResponse = {
    response_id: 9,
    respondent_name: 'Existing User',
    respondent_email: null,
    availabilities: [
      { slot_start: '2024-01-15T09:00:00.000Z', slot_end: '2024-01-15T10:00:00.000Z', availability_level: 1 },
    ],
  }

  it('prefills the form from an existing response when an edit token is in the URL', async () => {
    mockRespond({ existing })
    renderRespond('/polls/respond/respond-me?edit=tok-xyz')
    expect(await screen.findByDisplayValue('Existing User')).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: 'Update availability' }),
    ).toBeInTheDocument()
  })

  it.each([
    ['outside the range', { slot_start: '2024-01-15T11:00:00.000Z', slot_end: '2024-01-15T12:00:00.000Z', availability_level: 1 as const }, {}],
    ['of an old length', { slot_start: '2024-01-15T10:00:00.000Z', slot_end: '2024-01-15T10:30:00.000Z', availability_level: 1 as const }, {}],
    [
      'outside the daily hours',
      { slot_start: '2024-01-15T10:00:00.000Z', slot_end: '2024-01-15T11:00:00.000Z', availability_level: 1 as const },
      { window_timezone: 'UTC', window_start_hour: 9, window_end_hour: 10 },
    ],
  ])('drops a saved slot %s, says so, and saves the rest', async (_why, stale, window) => {
    const mock = mockRespond({
      poll: makePoll(window),
      existing: { ...existing, availabilities: [...existing.availabilities, stale] },
    })
    const { user } = renderRespond('/polls/respond/respond-me?edit=tok-xyz')
    await screen.findByDisplayValue('Existing User')
    expect(screen.getByText(/1 of your earlier answers is for a time this poll no longer offers/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Update availability' }))
    await screen.findByText('Response submitted')
    const put = mock.mock.calls.find(([, init]) => init?.method === 'PUT')!
    expect(JSON.parse(put[1]!.body as string).availabilities).toEqual(existing.availabilities)
  })

  it('updates the existing response and shows the success screen', async () => {
    mockRespond({ existing })
    const { user } = renderRespond('/polls/respond/respond-me?edit=tok-xyz')
    await screen.findByDisplayValue('Existing User')
    await user.click(screen.getByRole('button', { name: 'Update availability' }))
    expect(await screen.findByText('Response submitted')).toBeInTheDocument()
  })

  it('falls back to a fresh form when the edit token is invalid', async () => {
    mockRespond({ existing: new Error('bad token') })
    renderRespond('/polls/respond/respond-me?edit=garbage')
    // No prefill, plain submit button (create mode).
    expect(
      await screen.findByRole('button', { name: 'Submit availability' }),
    ).toBeInTheDocument()
  })
})

describe('PollRespond - results link', () => {
  it('shows a results link with the response count when responses exist', async () => {
    const agg: SlotAggregation[] = [
      {
        slot_start: '2024-01-15T09:00:00.000Z',
        slot_end: '2024-01-15T10:00:00.000Z',
        available_count: 2,
        if_needed_count: 0,
        total_count: 2,
        respondents: ['A', 'B'],
      },
    ]
    mockRespond({
      poll: makePoll({ response_count: 2 }),
      results: makeResults({ response_count: 2, aggregated: agg, poll: makePoll({ response_count: 2 }) }),
    })
    renderRespond()
    await screen.findByRole('heading', { name: 'Respond Poll' })
    expect(await screen.findByText(/2 responses so far/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'View full results' })).toHaveAttribute(
      'href',
      '/polls/results/respond-me',
    )
  })
})
