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
} from '@/test/utils'
import PollCreate from './PollCreate'
import { mcpEnvelopeJson } from '@/hooks/mcpEnvelope.testhelper'

// upsert -> error toggle. Auth's /auth/me answered generically.
function mockMcp(upsertResult: unknown | Error) {
  return mockFetch(async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    if (url.includes('/auth/me')) {
      return mockResponse({ json: { user_id: 1, scopes: ['*'] } })
    }
    if (mcpToolFromRequest(input, init) === 'polling_upsert_poll') {
      if (upsertResult instanceof Error) {
        return mockResponse({ status: 500, json: { detail: upsertResult.message } })
      }
      return mockResponse({ json: mcpEnvelopeJson(upsertResult) })
    }
    return mockResponse({ status: 404, json: { detail: 'not found' } })
  })
}

// Render PollCreate with a results sentinel so navigation is observable.
function renderCreate() {
  const user = userEvent.setup()
  render(
    <MemoryRouter initialEntries={['/polls/new']}>
      <Routes>
        <Route path="/polls/new" element={<PollCreate />} />
        <Route path="/polls/results/:slug" element={<div>Results for poll</div>} />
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

describe('PollCreate - rendering', () => {
  it('renders the create form with default field values', () => {
    mockMcp({})
    renderCreate()
    expect(screen.getByRole('heading', { name: 'New poll' })).toBeInTheDocument()
    expect(screen.getByLabelText(/Poll title/)).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Create poll' })).toBeInTheDocument()
  })

  it('disables submit until a title is entered', async () => {
    mockMcp({})
    const { user } = renderCreate()
    const submit = screen.getByRole('button', { name: 'Create poll' })
    expect(submit).toBeDisabled()
    await user.type(screen.getByLabelText(/Poll title/), 'Sprint Planning')
    expect(submit).toBeEnabled()
  })
})

describe('PollCreate - range validation', () => {
  it.each([
    ['End date', '2020-01-01', 'End date must be on or after the start date'],
    ['End hour', '9', 'End hour must be after the start hour'],
  ])('flags an %s before the start and blocks submit', async (label, value, message) => {
    mockMcp({})
    const { user } = renderCreate()
    await user.type(screen.getByLabelText(/Poll title/), 'Sprint Planning')
    const field = screen.getByLabelText(new RegExp(label))
    fireEvent.change(field, { target: { value } })
    expect(field).toHaveAccessibleDescription(message)
    expect(screen.getByRole('button', { name: 'Create poll' })).toBeDisabled()
  })
})

it('blocks a poll with more slots than one response can hold', async () => {
  mockMcp({})
  const { user } = renderCreate()
  await user.type(screen.getByLabelText(/Poll title/), 'Offsite')
  fireEvent.change(screen.getByLabelText(/Start date/), { target: { value: '2030-01-01' } })
  fireEvent.change(screen.getByLabelText(/End date/), { target: { value: '2030-01-09' } })
  const duration = screen.getByLabelText('Time slot duration')
  fireEvent.change(duration, { target: { value: '15' } })

  expect(duration).toHaveAccessibleDescription(/288 time slots; a poll can offer at most 200/)
  expect(screen.getByRole('button', { name: 'Create poll' })).toBeDisabled()

  fireEvent.change(duration, { target: { value: '30' } })
  expect(screen.getByRole('button', { name: 'Create poll' })).toBeEnabled()
})

// The server's 366-day limit needs no check of its own: a day offers at least one slot, so the slot cap binds first.
it('blocks a poll running longer than the server allows', async () => {
  mockMcp({})
  const { user } = renderCreate()
  await user.type(screen.getByLabelText(/Poll title/), 'Year planner')
  fireEvent.change(screen.getByLabelText(/Start date/), { target: { value: '2030-01-01' } })
  fireEvent.change(screen.getByLabelText(/End date/), { target: { value: '2031-01-02' } })
  fireEvent.change(screen.getByLabelText('Start hour'), { target: { value: '9' } })
  fireEvent.change(screen.getByLabelText('End hour'), { target: { value: '10' } })
  fireEvent.change(screen.getByLabelText('Time slot duration'), { target: { value: '60' } })

  expect(screen.getByLabelText('Time slot duration')).toHaveAccessibleDescription(/367 time slots/)
  expect(screen.getByRole('button', { name: 'Create poll' })).toBeDisabled()
})

describe('PollCreate - submission', () => {
  it('creates the poll and navigates to its results page on success', async () => {
    mockMcp({ slug: 'sprint-planning', id: 1 })
    const { user } = renderCreate()
    await user.type(screen.getByLabelText(/Poll title/), 'Sprint Planning')
    await user.click(screen.getByRole('button', { name: 'Create poll' }))
    expect(await screen.findByText('Results for poll')).toBeInTheDocument()
  })

  it('sends the entered title and daily hours to the upsert call', async () => {
    const fetchMock = mockMcp({ slug: 'abc', id: 2 })
    const { user } = renderCreate()
    await user.type(screen.getByLabelText(/Poll title/), 'Quarterly Review')
    await user.click(screen.getByRole('button', { name: 'Create poll' }))
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([u, init]) => mcpToolFromRequest(u, init) === 'polling_upsert_poll',
      )
      expect(call).toBeTruthy()
      const body = String(call?.[1]?.body)
      expect(body).toContain('Quarterly Review')
      expect(body).toContain('"window_start_hour":9,"window_end_hour":17')
    })
  })

  it('shows an error banner and stays on the form when creation fails', async () => {
    mockMcp(new Error('server exploded'))
    const { user } = renderCreate()
    await user.type(screen.getByLabelText(/Poll title/), 'Doomed Poll')
    await user.click(screen.getByRole('button', { name: 'Create poll' }))
    expect(
      await screen.findByText(/MCP polling_upsert_poll failed|server exploded/),
    ).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'New poll' })).toBeInTheDocument()
  })
})

describe('PollCreate - cancel', () => {
  it('navigates back to the poll list when cancel is clicked', async () => {
    mockMcp({})
    const { user } = renderCreate()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(await screen.findByText('Polls list')).toBeInTheDocument()
  })
})

describe('PollCreate - slot duration field', () => {
  it('lets the user pick a 60-minute slot duration', async () => {
    mockMcp({})
    const { user } = renderCreate()
    await user.selectOptions(screen.getByLabelText('Time slot duration'), '60')
    expect(screen.getByLabelText('Time slot duration')).toHaveValue('60')
  })
})
