import { describe, it, expect, beforeEach } from 'vitest'
import userEvent from '@testing-library/user-event'
import { renderWithRouter, screen, waitFor, within } from '@/test/utils'
import { mockFetch, mockFetchRoutes, mockResponse, mcpToolFromRequest, setAuthCookies, clearCookies } from '@/test/utils'
import { mcpEnvelopeJson, mcpResult, mcpToolError, mcpCallsTo } from '../../hooks/mcpEnvelope.testhelper'
import PeopleManagement from './PeopleManagement'

const authMe = {
  json: { user_id: 1, name: 'Admin', email: 'a@x.com', user_type: 'human', scopes: ['*'] },
}

const person = (overrides = {}) => ({
  id: 1,
  identifier: 'alice',
  display_name: 'Alice',
  aliases: [],
  contact_info: {},
  created_at: null,
  ...overrides,
})

beforeEach(() => {
  clearCookies()
  setAuthCookies()
})

describe('PeopleManagement list states', () => {
  it('shows loading state initially', () => {
    mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
    })
    renderWithRouter(<PeopleManagement />)
    expect(screen.getByText('Loading...')).toBeInTheDocument()
  })

  it('renders empty state when no people exist', async () => {
    mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
    })
    renderWithRouter(<PeopleManagement />)
    expect(
      await screen.findByText(/No people tracked yet/),
    ).toBeInTheDocument()
  })

  it('renders a populated list and the summary count', async () => {
    mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person(), person({ id: 2, identifier: 'bob', display_name: 'Bob' })] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
    })
    renderWithRouter(<PeopleManagement />)
    expect(await screen.findByText('Alice')).toBeInTheDocument()
    expect(screen.getByText('Bob')).toBeInTheDocument()
    expect(screen.getByText('Showing 2 people')).toBeInTheDocument()
  })

  it('says the list was capped even when a team filter leaves fewer people', async () => {
    const many = Array.from({ length: 200 }, (_, i) => person({ id: i + 1, identifier: `p${i}`, display_name: `P${i}` }))
    mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: many }),
      teams_list_all: mcpResult({ teams: [{ id: 5, name: 'Core' }], count: 1 }),
      teams_fetch: mcpResult({ team: { id: 5, name: 'Core', members: [{ identifier: 'p1' }] } }),
    })
    const user = userEvent.setup()
    renderWithRouter(<PeopleManagement />)
    await user.selectOptions(await screen.findByRole('combobox', { name: 'Team' }), '5')
    expect(await screen.findByText(/Showing 1 person, from the first 200 loaded/)).toBeInTheDocument()
  })

  it('shows a failed first load as an error with Retry, not as an empty list', async () => {
    let fail = true
    mockFetch(async (input, init) => {
      if (String(input).includes('/auth/me')) return mockResponse(authMe)
      const tool = mcpToolFromRequest(input, init)
      if (tool === 'people_list_all' && fail) return mockResponse({ status: 500, json: { detail: 'oops' } })
      if (tool === 'people_list_all') return mockResponse({ json: mcpEnvelopeJson({ people: [person()] }) })
      return mockResponse({ json: mcpEnvelopeJson({ teams: [], count: 0 }) })
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    const retry = await screen.findByRole('button', { name: 'Retry' })
    expect(screen.queryByText(/No people tracked yet/)).not.toBeInTheDocument()

    fail = false
    await user.click(retry)
    expect(await screen.findByText('Alice')).toBeInTheDocument()
  })
})

describe('PeopleManagement with teams off', () => {
  it('does not load teams or offer the team filter', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person()] }),
      teams_list_all: mcpResult({ teams: [{ id: 1, name: 'Core', slug: 'core' }], count: 1 }),
    })
    renderWithRouter(<PeopleManagement />, { modules: new Set() })

    await screen.findByText('Alice')
    expect(screen.queryByLabelText('Team')).not.toBeInTheDocument()
    expect(mcpCallsTo(fetchMock, 'teams_list_all')).toHaveLength(0)
  })
})

describe('PeopleManagement create flow', () => {
  it('opens the create modal, submits, and closes on success', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
      people_upsert: mcpResult({ success: true }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText(/No people tracked yet/)

    await user.click(screen.getByRole('button', { name: 'New person' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText(/Display name/), 'Carol')
    await user.click(within(dialog).getByRole('button', { name: 'Create person' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    const upsert = mcpCallsTo(fetchMock, 'people_upsert')[0]
    expect(upsert).toBeTruthy()
  })

  it('shows an error inside the modal when create fails', async () => {
    mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
      people_upsert: { status: 500, json: { detail: 'nope' } },
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText(/No people tracked yet/)

    await user.click(screen.getByRole('button', { name: 'New person' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText(/Display name/), 'Carol')
    await user.click(within(dialog).getByRole('button', { name: 'Create person' }))

    expect(await within(screen.getByRole('dialog')).findByRole('alert')).toBeInTheDocument()
  })
})

describe('PeopleManagement edit flow', () => {
  it('opens the edit modal prefilled and submits an update', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person()] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
      people_upsert: mcpResult({ success: true }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    await user.click(screen.getByRole('button', { name: 'Edit' }))
    const dialog = screen.getByRole('dialog')
    expect(within(dialog).getByLabelText(/Display name/)).toHaveValue('Alice')
    await user.click(within(dialog).getByRole('button', { name: 'Save changes' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    const upsert = mcpCallsTo(fetchMock, 'people_upsert')[0]
    expect(upsert).toBeTruthy()
  })
})

describe('PeopleManagement delete flow', () => {
  it('confirms deletion via the dialog and issues the delete call', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person()] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
      people_delete: mcpResult({ deleted: true, identifier: 'alice', display_name: 'Alice' }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }))

    await waitFor(() => {
      const del = mcpCallsTo(fetchMock, 'people_delete')[0]
      expect(del).toBeTruthy()
    })
  })

  it('cancels deletion without calling delete', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person()] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }))

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    const del = mcpCallsTo(fetchMock, 'people_delete')[0]
    expect(del).toBeFalsy()
  })
})

describe('PeopleManagement search and tag filtering', () => {
  it('debounces search input and forwards the term to people_list_all', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person()] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    await user.type(screen.getByPlaceholderText(/Search by name/), 'bob')

    await waitFor(() => {
      const searchCall = mcpCallsTo(fetchMock, 'people_list_all').find(
        (c) => JSON.parse(c[1].body).params.arguments.search === 'bob',
      )
      expect(searchCall).toBeTruthy()
    })
  })

  it('keeps the search box focused while reloading after an empty result', async () => {
    let release: (() => void) | null = null
    mockFetch(async (input, init) => {
      if (String(input).endsWith('/auth/me')) return mockResponse(authMe)
      const tool = mcpToolFromRequest(input, init)
      if (tool === 'people_list_all' && JSON.parse(String(init?.body)).params.arguments.search === 'zzz') {
        await new Promise<void>((resolve) => { release = resolve })
      }
      if (tool === 'people_list_all') return mockResponse(mcpResult({ people: [] }))
      return mockResponse(mcpResult({ teams: [], count: 0 }))
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText(/No people tracked yet/)
    await user.type(screen.getByPlaceholderText(/Search by name/), 'zz')
    expect(await screen.findByText(/No people found matching your search/)).toBeInTheDocument()
    await user.type(screen.getByPlaceholderText(/Search by name/), 'z')
    await waitFor(() => expect(release).not.toBeNull())
    await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh people' })).toBeDisabled())
    expect(screen.getByPlaceholderText(/Search by name/)).toHaveFocus()
    release!()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh people' })).toBeEnabled())
    expect(screen.getByPlaceholderText(/Search by name/)).toHaveFocus()
  })
})

describe('PeopleManagement team filter', () => {
  it('renders the team filter dropdown when teams exist and filters by team', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      teams_list_all: mcpResult({ teams: [{ id: 7, name: 'Eng', slug: 'eng', member_count: 3 }], count: 1 }),
      people_list_all: mcpResult({ people: [person(), person({ id: 2, identifier: 'bob', display_name: 'Bob' })] }),
      teams_fetch: mcpResult({ team: { id: 7, members: [{ id: 1, identifier: 'alice', display_name: 'Alice' }] } }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    await user.selectOptions(screen.getByRole('combobox', { name: 'Team' }), '7')

    // Only Alice (a member of team 7) remains after the team filter
    await waitFor(() => expect(screen.queryByText('Bob')).not.toBeInTheDocument())
    expect(screen.getByText('Alice')).toBeInTheDocument()
    expect(mcpCallsTo(fetchMock, 'teams_fetch').length > 0).toBe(true)
  })
})

describe('PeopleManagement merge flow', () => {
  it('selects two people, opens the merge modal, and merges', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({
        people: [person(), person({ id: 2, identifier: 'bob', display_name: 'Bob' })],
      }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
      people_merge: mcpResult({ success: true, merged_from: ['bob'] }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    const checkboxes = screen.getAllByRole('checkbox', { name: /for merge/ })
    await user.click(checkboxes[0])
    await user.click(checkboxes[1])
    expect(screen.getByText('2 selected')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Merge$/ }))
    expect(screen.getByRole('heading', { name: 'Merge people' })).toBeInTheDocument()
    expect(within(screen.getByRole('group', { name: 'Person to keep' })).getAllByRole('radio')).toHaveLength(2)
    await user.click(screen.getByRole('button', { name: 'Merge people' }))

    await waitFor(() => {
      const merge = mcpCallsTo(fetchMock, 'people_merge')[0]
      expect(merge).toBeTruthy()
    })
  })

  it('shows a merge failure inside the merge modal', async () => {
    mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person(), person({ id: 2, identifier: 'bob', display_name: 'Bob' })] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
      people_merge: mcpResult({ success: false, error: 'merge refused' }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')
    const checkboxes = screen.getAllByRole('checkbox', { name: /for merge/ })
    await user.click(checkboxes[0])
    expect(screen.getByText('Select one more person to merge')).toBeInTheDocument()
    await user.click(checkboxes[1])
    await user.click(screen.getByRole('button', { name: /Merge$/ }))
    await user.click(screen.getByRole('button', { name: 'Merge people' }))
    expect(await within(screen.getByRole('dialog')).findByText('merge refused')).toBeInTheDocument()
  })

  it('clears merge selection', async () => {
    mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person(), person({ id: 2, identifier: 'bob', display_name: 'Bob' })] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    const checkboxes = screen.getAllByRole('checkbox', { name: /for merge/ })
    await user.click(checkboxes[0])
    expect(screen.getByText('1 selected')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Clear' }))
    expect(screen.queryByText('1 selected')).not.toBeInTheDocument()
  })
})

describe('PeopleManagement expand', () => {
  it('fetches teams and tidbits when a card is expanded', async () => {
    const fetchMock = mockFetchRoutes({
      '/auth/me': authMe,
      people_list_all: mcpResult({ people: [person({ aliases: ['ali'] })] }),
      teams_list_all: mcpResult({ teams: [], count: 0 }),
      people_fetch: mcpResult(person({ teams: [{ id: 3, slug: 'eng', name: 'Eng' }] })),
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await screen.findByText('Alice')

    await user.click(screen.getByRole('button', { name: 'Alice' }))

    await waitFor(() => {
      expect(mcpCallsTo(fetchMock, 'people_fetch').length > 0).toBe(true)
    })
  })
})

describe('PeopleManagement failed expand loads', () => {
  // people_fetch serves both loads: include_teams for teams, include_tidbits for tidbits.
  const serve = (state: { failing: boolean }) => mockFetch(async (input, init) => {
    const tool = mcpToolFromRequest(input, init)
    if (tool === 'people_list_all') return mockResponse({ json: mcpEnvelopeJson({ people: [person()] }) })
    if (tool === 'teams_list_all') return mockResponse({ json: mcpEnvelopeJson({ teams: [], count: 0 }) })
    if (tool !== 'people_fetch') return mockResponse(authMe)
    if (state.failing) return mockResponse({ status: 500, json: { detail: 'down' } })
    const teams = String(init?.body).includes('"include_teams":true')
    return mockResponse({ json: mcpEnvelopeJson(teams
      ? person({ teams: [{ id: 3, slug: 'eng', name: 'Eng' }] })
      : person({ tidbits: [{ id: 7, person_id: 1, content: 'Likes tea', creator_id: 1 }] })) })
  })

  it('says the teams and tidbits failed to load and retries them', async () => {
    const state = { failing: true }
    serve(state)
    const { user } = renderWithRouter(<PeopleManagement />)
    await user.click(await screen.findByRole('button', { name: 'Alice' }))
    expect(await screen.findByText(/Couldn't load teams/)).toBeInTheDocument()
    expect(await screen.findByText(/Couldn't load tidbits/)).toBeInTheDocument()
    expect(screen.queryByText('No tidbits yet')).not.toBeInTheDocument()
    state.failing = false
    await user.click(screen.getByRole('button', { name: 'Retry loading teams' }))
    await user.click(screen.getByRole('button', { name: 'Retry loading tidbits' }))
    expect(await screen.findByText('Eng')).toBeInTheDocument()
    expect(await screen.findByText('Likes tea')).toBeInTheDocument()
    expect(screen.queryByText(/Couldn't load/)).not.toBeInTheDocument()
  })

  it('refetches failed loads when the card is expanded again', async () => {
    const state = { failing: true }
    const fetchMock = serve(state)
    const { user } = renderWithRouter(<PeopleManagement />)
    await user.click(await screen.findByRole('button', { name: 'Alice' }))
    await waitFor(() => expect(mcpCallsTo(fetchMock, 'people_fetch')).toHaveLength(2))
    await waitFor(() => expect(screen.queryByText(/Loading (teams|tidbits)/)).not.toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Alice' }))
    state.failing = false
    await user.click(screen.getByRole('button', { name: 'Alice' }))
    expect(await screen.findByText('Eng')).toBeInTheDocument()
    expect(await screen.findByText('Likes tea')).toBeInTheDocument()
  })
})

describe('PeopleManagement tidbits', () => {
  const tidbit = { id: 7, person_id: 1, content: 'Likes tea', tidbit_type: 'preference', source: null, sensitivity: 'basic', project_id: null, tags: ['drinks'], creator_id: 1, created_at: null }

  const routes = (extra: Record<string, ReturnType<typeof mcpResult>>) => mockFetchRoutes({
    '/auth/me': authMe,
    people_list_all: mcpResult({ people: [person()] }),
    teams_list_all: mcpResult({ teams: [], count: 0 }),
    teams_fetch: mcpResult({ teams: [] }),
    people_fetch: mcpResult(person({ tidbits: [tidbit] })),
    ...extra,
  })

  const expand = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(await screen.findByRole('button', { name: 'Alice' }))
    await screen.findByText('Likes tea')
  }

  it('adds a tidbit with the form values', async () => {
    const fetchMock = routes({ people_tidbit_add: mcpResult({ status: 'queued' }) })
    const { user } = renderWithRouter(<PeopleManagement />)
    await expand(user)

    await user.click(screen.getByRole('button', { name: 'Add tidbit' }))
    const dialog = screen.getByRole('dialog')
    expect(within(dialog).getByText('Only visible to you.')).toBeInTheDocument()
    await user.type(within(dialog).getByLabelText(/Content/), 'Allergic to nuts')
    await user.type(within(dialog).getByLabelText('Tags'), 'health, food')
    await user.selectOptions(within(dialog).getByLabelText('Sensitivity'), 'internal')
    await user.click(within(dialog).getByRole('button', { name: 'Add tidbit' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByText('Allergic to nuts')).toBeInTheDocument()
    expect(JSON.parse(mcpCallsTo(fetchMock, 'people_tidbit_add')[0][1].body).params.arguments).toEqual({
      identifier: 'alice', content: 'Allergic to nuts', tidbit_type: 'note', tags: ['health', 'food'], sensitivity: 'internal',
    })
  })

  it('edits a tidbit, prefilled, by id', async () => {
    const fetchMock = routes({ people_tidbit_update: mcpResult({ id: 7 }) })
    const { user } = renderWithRouter(<PeopleManagement />)
    await expand(user)

    await user.click(screen.getByRole('button', { name: /Edit tidbit: Likes tea/ }))
    const dialog = screen.getByRole('dialog')
    expect(within(dialog).getByLabelText(/Content/)).toHaveValue('Likes tea')
    await user.type(within(dialog).getByLabelText(/Content/), ' a lot')
    await user.click(within(dialog).getByRole('button', { name: 'Save changes' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(JSON.parse(mcpCallsTo(fetchMock, 'people_tidbit_update')[0][1].body).params.arguments).toEqual({
      tidbit_id: 7, content: 'Likes tea a lot', tidbit_type: 'preference', tags: ['drinks'], sensitivity: 'basic',
    })
  })

  it('shows the server error inside the modal when saving fails', async () => {
    routes({ people_tidbit_update: mcpToolError('You can only edit tidbits you created') })
    const { user } = renderWithRouter(<PeopleManagement />)
    await expand(user)

    await user.click(screen.getByRole('button', { name: /Edit tidbit/ }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Save changes' }))

    expect(await within(screen.getByRole('dialog')).findByRole('alert')).toHaveTextContent('You can only edit tidbits you created')
  })

  it('deletes a tidbit after confirming, and shows a failure on the page', async () => {
    const fetchMock = routes({ people_tidbit_delete: mcpToolError('You can only delete tidbits you created') })
    const { user } = renderWithRouter(<PeopleManagement />)
    await expand(user)

    await user.click(screen.getByRole('button', { name: /Delete tidbit/ }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }))

    expect(await screen.findByText('You can only delete tidbits you created')).toBeInTheDocument()
    expect(JSON.parse(mcpCallsTo(fetchMock, 'people_tidbit_delete')[0][1].body).params.arguments).toEqual({ tidbit_id: 7 })
  })

  it('hides Edit and Delete on tidbits the user did not create', async () => {
    routes({
      '/auth/me': { json: { ...authMe.json, user_id: 2, scopes: ['people:read'] } },
    })
    const { user } = renderWithRouter(<PeopleManagement />)
    await expand(user)

    expect(screen.getByRole('button', { name: 'Add tidbit' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Edit tidbit/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Delete tidbit/ })).not.toBeInTheDocument()
  })
})
