import { describe, it, expect, beforeEach } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { renderWithUser, mockFetch, mockFetchRoutes, mockResponse, setAuthCookies, clearCookies } from '@/test/utils'
import { GitHubPanel } from './GitHubPanel'

const authMe = { json: { user_id: 1, name: 'A', email: 'a@b.c', user_type: 'human', scopes: ['*'] } }

const repo = {
  id: 50,
  account_id: 4,
  owner: 'octocat',
  name: 'hello',
  repo_path: 'octocat/hello',
  track_issues: true,
  track_prs: true,
  track_comments: false,
  track_project_fields: false,
  labels_filter: [],
  state_filter: null,
  tags: [],
  check_interval: 60,
  full_sync_interval: 1440,
  last_sync_at: null,
  last_full_sync_at: null,
  active: true,
  created_at: '',
  content_mode: 'full',
}

const account = (overrides = {}) => ({
  llm_key: { choice: 'default', key_id: null, label: 'personal', provider: 'anthropic', paid_by_you: true, runs: true, can_choose_default: true },
  id: 4,
  name: 'My GH',
  verified_login: 'octocat',
  auth_type: 'pat',
  has_access_token: true,
  has_private_key: false,
  app_id: null,
  installation_id: null,
  active: true,
  last_sync_at: null,
  created_at: '',
  updated_at: '',
  repos: [],
  ...overrides,
})

const routes = (accounts: unknown[] = [], projects: unknown[] = []) => ({
  // account-scoped projects route must precede the broader /github/accounts list
  '/github/accounts/4/projects': { json: projects },
  '/github/accounts': { json: accounts },
  '/auth/me': authMe,
  __default: { json: {} },
})

beforeEach(() => {
  clearCookies()
  setAuthCookies()
})

describe('GitHubPanel load states', () => {
  it('prompts to add an account first when none exist', async () => {
    mockFetchRoutes(routes([]))
    renderWithUser(<GitHubPanel />)
    expect(screen.getByText('Loading...')).toBeInTheDocument()
    await waitFor(() =>
      expect(screen.getByText(/No GitHub accounts yet. Add a GitHub account first./)).toBeInTheDocument(),
    )
  })

  it('renders an account with no repos/projects tracked', async () => {
    mockFetchRoutes(routes([account()]))
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    expect(screen.getByText('No repositories tracked')).toBeInTheDocument()
    expect(screen.getByText('No projects tracked')).toBeInTheDocument()
    expect(screen.getByText('Repositories (0)')).toBeInTheDocument()
  })

  it('says when the project list failed to load, and retries it', async () => {
    const table: Record<string, { status?: number; json: unknown }> = { ...routes([account()]), '/github/accounts/4/projects': { status: 500, json: { detail: 'token expired' } } }
    mockFetchRoutes(table)
    const { user } = renderWithUser(<GitHubPanel />)
    expect(await screen.findByText(/Couldn't load projects: token expired/)).toBeInTheDocument()
    expect(screen.queryByText('No projects tracked')).not.toBeInTheDocument()

    table['/github/accounts/4/projects'] = { status: 200, json: [] }
    await user.click(screen.getByRole('button', { name: 'Retry' }))

    expect(await screen.findByText('No projects tracked')).toBeInTheDocument()
  })

  it('renders a tracked repo with its tracking badges', async () => {
    mockFetchRoutes(routes([account({ repos: [repo] })]))
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    expect(screen.getByText('Issues')).toBeInTheDocument()
    expect(screen.getByText('PRs')).toBeInTheDocument()
    expect(screen.queryByText('Comments')).not.toBeInTheDocument()
    expect(screen.getByText('Repositories (1)')).toBeInTheDocument()
  })

  it('shows an error state when the accounts fetch fails', async () => {
    mockFetchRoutes({ ...routes([]), '/github/accounts': { status: 500, json: {} } })
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument())
  })
})

describe('GitHubPanel repo actions', () => {
  it('shows a paused repo with a Resume action', async () => {
    mockFetchRoutes(routes([account({ repos: [{ ...repo, active: false }] })]))
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    expect(screen.getAllByText('Inactive')).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Resume' })).toBeInTheDocument()
  })

  it('pauses a repo with a PATCH', async () => {
    const mock = mockFetchRoutes(routes([account({ repos: [repo] })]))
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Pause' }))
    await waitFor(() => {
      const patch = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/repos/50') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(patch).toBeTruthy()
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toEqual({ active: false })
    })
  })

  it('removes a repo with a DELETE', async () => {
    const mock = mockFetchRoutes(routes([account({ repos: [repo] })]))
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Remove' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }))
    await waitFor(() => {
      const del = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/repos/50') && (init as RequestInit)?.method === 'DELETE',
      )
      expect(del).toBeTruthy()
    })
  })

  it('syncs a repo with a POST', async () => {
    const mock = mockFetchRoutes(routes([account({ repos: [repo] })]))
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Sync' }))
    await waitFor(() => {
      const sync = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/repos/50/sync') && (init as RequestInit)?.method === 'POST',
      )
      expect(sync).toBeTruthy()
    })
  })

  it('disables the Add Repo button when the account is inactive', async () => {
    mockFetchRoutes(routes([account({ active: false })]))
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Add repo' })).toBeDisabled()
  })
})

describe('GitHubPanel add repo form', () => {
  it('lists available repos and submits add for the newly checked repo', async () => {
    // available-repos route must precede the broader /github/accounts list
    const mock = mockFetchRoutes({
      '/github/accounts/4/available-repos': {
        json: [
          { owner: 'octocat', name: 'hello', full_name: 'octocat/hello', description: 'demo', private: false, html_url: null },
        ],
      },
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByText('octocat/hello')
    await user.click(within(dialog).getByRole('button', { name: 'Refresh from GitHub' }))
    await within(dialog).findByText('octocat/hello')
    expect(within(dialog).getByRole('button', { name: 'Refresh from GitHub' })).toHaveFocus()
    await user.click(within(dialog).getByRole('checkbox'))
    await user.click(within(dialog).getByRole('button', { name: /Add 1 repo$/ }))
    await waitFor(() => {
      const post = mock.mock.calls.find(
        ([url, init]) => String(url).endsWith('/accounts/4/repos') && (init as RequestInit)?.method === 'POST',
      )
      expect(post).toBeTruthy()
      expect(JSON.parse((post![1] as RequestInit).body as string)).toMatchObject({ owner: 'octocat', name: 'hello' })
    })
  })

  it.each([
    ['full', 'Issue and PR text, comments and diffs are stored and indexed for search.'],
    ['metadata', 'Stores titles, state and activity, but not issue or PR text, comments, review text or code. Nothing is indexed; subscriptions still fire.'],
  ])('sends content_mode %s for new repos and explains it', async (mode, hint) => {
    const mock = mockFetchRoutes({
      '/github/accounts/4/available-repos': {
        json: [
          { owner: 'octocat', name: 'hello', full_name: 'octocat/hello', description: 'demo', private: false, html_url: null },
        ],
      },
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByText('octocat/hello')
    await user.click(within(dialog).getByRole('checkbox'))
    const content = within(dialog).getByLabelText('Content')
    expect(content).toHaveValue('full')
    await user.selectOptions(content, mode)
    expect(within(dialog).getByText(hint)).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: /Add 1 repo$/ }))
    await waitFor(() => {
      const post = mock.mock.calls.find(
        ([url, init]) => String(url).endsWith('/accounts/4/repos') && (init as RequestInit)?.method === 'POST',
      )
      expect(JSON.parse((post![1] as RequestInit).body as string)).toMatchObject({ owner: 'octocat', name: 'hello', content_mode: mode })
    })
  })
})

describe('GitHubPanel manage repos', () => {
  it('stays open while a save is running', async () => {
    const mock = mockFetchRoutes({
      '/github/accounts/4/available-repos': {
        json: [{ owner: 'octocat', name: 'hello', full_name: 'octocat/hello', description: 'demo', private: false, html_url: null }],
      },
      ...routes([account()]),
    })
    const respond = mock.getMockImplementation()!
    mock.mockImplementation((input, init) => (String(input).endsWith('/accounts/4/repos') && init?.method === 'POST'
      ? new Promise<Response>(() => {})
      : respond(input, init)))
    const { user } = renderWithUser(<GitHubPanel />)
    await user.click(await screen.findByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(await within(dialog).findByRole('checkbox'))
    await user.click(within(dialog).getByRole('button', { name: /Add 1 repo$/ }))
    await within(dialog).findByRole('button', { name: 'Adding octocat/hello...' })

    await user.keyboard('{Escape}')

    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })
})

describe('GitHubPanel repo content mode', () => {
  it.each([
    ['metadata', 1],
    ['full', 0],
  ])('shows the metadata-only badge for a %s repo %i times', async (mode, count) => {
    mockFetchRoutes(routes([account({ repos: [{ ...repo, content_mode: mode }] })]))
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    expect(screen.queryAllByText('Metadata only')).toHaveLength(count)
  })

  it.each([
    ['full', 'Stop storing content', 'metadata', /Later syncs keep titles, state and activity, .* Content stored earlier stays as it is/],
    ['metadata', 'Store content', 'full', /What is stored already stays as it is/],
  ])('switches a %s repo with %s after confirming', async (mode, label, next, warning) => {
    const mock = mockFetchRoutes(routes([account({ repos: [{ ...repo, content_mode: mode }] })]))
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: label }))
    const dialog = screen.getByRole('dialog')
    expect(within(dialog).getByText(warning)).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: label }))
    await waitFor(() => {
      const patch = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/repos/50') && (init as RequestInit)?.method === 'PATCH',
      )
      expect(JSON.parse((patch![1] as RequestInit).body as string)).toEqual({ content_mode: next })
    })
  })
})

describe('GitHubPanel project actions', () => {
  it('renders a tracked project with its item count', async () => {
    const project = {
      id: 70,
      account_id: 4,
      node_id: 'n1',
      number: 12,
      owner_type: 'org',
      owner_login: 'octocat',
      title: 'Roadmap',
      short_description: null,
      readme: null,
      url: 'https://github.com/orgs/octocat/projects/12',
      public: true,
      closed: false,
      fields: [],
      items_total_count: 5,
      github_created_at: null,
      github_updated_at: null,
      last_sync_at: null,
      created_at: '',
    }
    mockFetchRoutes(routes([account()], [project]))
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText(/Roadmap/)).toBeInTheDocument())
    expect(screen.getByText('5 items')).toBeInTheDocument()
    expect(screen.getByText('Projects (1)')).toBeInTheDocument()
  })

  it('removes a project with a DELETE', async () => {
    const project = {
      id: 70, account_id: 4, node_id: 'n1', number: 12, owner_type: 'org', owner_login: 'octocat',
      title: 'Roadmap', short_description: null, readme: null, url: 'https://x', public: true, closed: false,
      fields: [], items_total_count: 0, github_created_at: null, github_updated_at: null, last_sync_at: null, created_at: '',
    }
    const mock = mockFetchRoutes({
      '/github/projects/70': { json: {} },
      ...routes([account()], [project]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText(/Roadmap/)).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Remove' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }))
    await waitFor(() => {
      const del = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/github/projects/70') && (init as RequestInit)?.method === 'DELETE',
      )
      expect(del).toBeTruthy()
    })
  })

  it('renders a project with >3 fields showing a "+N" overflow badge', async () => {
    const project = {
      id: 71, account_id: 4, node_id: 'n2', number: 13, owner_type: 'org', owner_login: 'octocat',
      title: 'BigBoard', short_description: null, readme: null, url: 'https://x', public: true, closed: false,
      fields: [
        { id: 'f1', name: 'Status' }, { id: 'f2', name: 'Priority' },
        { id: 'f3', name: 'Size' }, { id: 'f4', name: 'Sprint' }, { id: 'f5', name: 'Owner' },
      ],
      items_total_count: 9, github_created_at: null, github_updated_at: null, last_sync_at: null, created_at: '',
    }
    mockFetchRoutes(routes([account()], [project]))
    renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText(/BigBoard/)).toBeInTheDocument())
    expect(screen.getByText('Status')).toBeInTheDocument()
    expect(screen.getByText('Size')).toBeInTheDocument()
    expect(screen.queryByText('Sprint')).not.toBeInTheDocument()
    expect(screen.getByText('+2')).toBeInTheDocument()
  })
})

const availProjectsRoute = (projects: unknown[]) => ({
  '/github/accounts/4/available-projects': { json: projects },
})

const availProject = (o = {}) => ({
  number: 5,
  title: 'Roadmap 2030',
  short_description: 'planning board',
  items_total_count: 12,
  closed: false,
  ...o,
})

describe('GitHubPanel add project form', () => {
  it('loads available projects after entering an owner and submits the selected one', async () => {
    const mock = mockFetchRoutes({
      ...availProjectsRoute([availProject(), availProject({ number: 6, title: 'Other', short_description: null })]),
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByPlaceholderText('e.g., my-organization'), 'octocat')
    const radioLabel = (await within(dialog).findByText(/Roadmap 2030/)).closest('label')!
    await user.click(within(radioLabel).getByRole('radio'))
    await user.click(within(dialog).getByRole('button', { name: 'Add project' }))
    await waitFor(() => {
      const post = mock.mock.calls.find(
        ([url, init]) => String(url).endsWith('/accounts/4/projects') && (init as RequestInit)?.method === 'POST',
      )
      expect(post).toBeTruthy()
      expect(JSON.parse((post![1] as RequestInit).body as string)).toEqual({
        owner: 'octocat', project_number: 5, is_org: true,
      })
    })
  })

  it('fetches projects once the owner is typed and disables submit until one is picked', async () => {
    const mock = mockFetchRoutes({ ...availProjectsRoute([availProject()]), ...routes([account()]) })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByPlaceholderText('e.g., my-organization'), 'octocat')
    await within(dialog).findByText(/Roadmap 2030/)
    expect(mock.mock.calls.filter(([url]) => String(url).includes('available-projects'))).toHaveLength(1)
    // The submit button is disabled until a project is selected.
    expect(within(dialog).getByRole('button', { name: 'Add project' })).toBeDisabled()
  })

  it('filters available projects by the search box and shows no-match text', async () => {
    mockFetchRoutes({
      ...availProjectsRoute([availProject({ number: 5, title: 'Alpha' }), availProject({ number: 6, title: 'Beta', short_description: null })]),
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByPlaceholderText('e.g., my-organization'), 'octocat')
    await within(dialog).findByText(/Alpha/)
    await user.type(within(dialog).getByPlaceholderText('Filter projects...'), 'Beta')
    await waitFor(() => expect(within(dialog).queryByText(/Alpha/)).not.toBeInTheDocument())
    expect(within(dialog).getByText(/Beta/)).toBeInTheDocument()
    await user.clear(within(dialog).getByPlaceholderText('Filter projects...'))
    await user.type(within(dialog).getByPlaceholderText('Filter projects...'), 'zzz')
    expect(await within(dialog).findByText('No matching projects')).toBeInTheDocument()
  })

  it.each(['octocat', 'OctoCat'])('marks already-added projects as disabled and labels closed ones (owner typed as %s)', async typed => {
    const existing = {
      id: 70, account_id: 4, node_id: 'n1', number: 5, owner_type: 'org', owner_login: 'octocat',
      title: 'Roadmap 2030', short_description: null, readme: null, url: 'https://x', public: true, closed: false,
      fields: [], items_total_count: 0, github_created_at: null, github_updated_at: null, last_sync_at: null, created_at: '',
    }
    mockFetchRoutes({
      ...availProjectsRoute([availProject({ number: 5, title: 'Roadmap 2030' }), availProject({ number: 9, title: 'Archived', closed: true })]),
      ...routes([account()], [existing]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByPlaceholderText('e.g., my-organization'), typed)
    const addedLabel = (await within(dialog).findByText('(already added)')).closest('label')!
    expect(within(dialog).getByText('(closed)')).toBeInTheDocument()
    expect(within(addedLabel).getByRole('radio')).toBeDisabled()
  })

  it('shows the empty-projects message when the owner has none', async () => {
    mockFetchRoutes({ ...availProjectsRoute([]), ...routes([account()]) })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByPlaceholderText('e.g., my-organization'), 'nobody')
    expect(await within(dialog).findByText('No projects found for nobody')).toBeInTheDocument()
  })

  it('shows an error when loading available projects fails', async () => {
    mockFetchRoutes({
      '/github/accounts/4/available-projects': { status: 500, json: { detail: 'boom proj' } },
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByPlaceholderText('e.g., my-organization'), 'octocat')
    expect(await within(dialog).findByText('boom proj')).toBeInTheDocument()
  })

  it('reloads available projects when the owner type switches to User', async () => {
    const mock = mockFetchRoutes({ ...availProjectsRoute([availProject()]), ...routes([account()]) })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByPlaceholderText('e.g., my-organization'), 'octocat')
    await within(dialog).findByText(/Roadmap 2030/)
    await user.click(within(dialog).getByLabelText('User'))
    await waitFor(() => {
      const userCall = mock.mock.calls.find(
        ([url]) => String(url).includes('available-projects') && String(url).includes('is_org=false'),
      )
      expect(userCall).toBeTruthy()
    })
  })

  it('cancels the add-project form', async () => {
    mockFetchRoutes({ ...availProjectsRoute([availProject()]), ...routes([account()]) })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add project' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })
})

const availRepo = (o = {}) => ({
  owner: 'octocat', name: 'hello', full_name: 'octocat/hello',
  description: 'demo', private: false, html_url: null, ...o,
})

describe('GitHubPanel repo form selection helpers', () => {
  it('uses All/None to bulk-toggle and updates the monitored count', async () => {
    mockFetchRoutes({
      '/github/accounts/4/available-repos': {
        json: [availRepo(), availRepo({ name: 'world', full_name: 'octocat/world', private: true })],
      },
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByText('octocat/hello')
    expect(within(dialog).getByText('private')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'All' }))
    expect(within(dialog).getByText('2 monitored of 2')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'None' }))
    expect(within(dialog).getByText('0 monitored of 2')).toBeInTheDocument()
  })

  it('removes a deselected existing repo via the manage form', async () => {
    const mock = mockFetchRoutes({
      '/github/accounts/4/available-repos': { json: [availRepo()] },
      '/github/accounts/4/repos/50': { json: {} },
      ...routes([account({ repos: [repo] })]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/hello')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    // The existing repo is pre-checked; uncheck it to mark for removal.
    await user.click(within(dialog).getByRole('checkbox'))
    await user.click(within(dialog).getByRole('button', { name: /Remove 1 repo$/ }))
    await waitFor(() => {
      const del = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/repos/50') && (init as RequestInit)?.method === 'DELETE',
      )
      expect(del).toBeTruthy()
    })
  })

  it('filters repos and shows the no-match message', async () => {
    mockFetchRoutes({
      '/github/accounts/4/available-repos': {
        json: [availRepo({ name: 'alpha', full_name: 'octocat/alpha' }), availRepo({ name: 'beta', full_name: 'octocat/beta' })],
      },
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByText('octocat/alpha')
    await user.type(within(dialog).getByPlaceholderText('Filter repositories...'), 'zzz')
    expect(await within(dialog).findByText('No matching repositories')).toBeInTheDocument()
  })

  it('shows an error when loading available repos fails', async () => {
    mockFetchRoutes({
      '/github/accounts/4/available-repos': { status: 500, json: {} },
      ...routes([account()]),
    })
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('My GH')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText(/Failed to fetch available repos/)).toBeInTheDocument()
  })
})

describe('GitHubPanel repo form partial failure', () => {
  it('reloads tracked repos after a failed batch so a retry does not repeat removals', async () => {
    const repo2 = { ...repo, id: 51, name: 'world', repo_path: 'octocat/world' }
    let tracked = [repo, repo2]
    const mock = mockFetch(async (input) => {
      const url = String(input)
      if (url.includes('/available-repos')) return mockResponse({ json: [availRepo(), availRepo({ name: 'world', full_name: 'octocat/world' })] })
      if (url.includes('/repos/50')) {
        tracked = tracked.filter(r => r.id !== 50)
        return mockResponse({ json: {} })
      }
      if (url.includes('/repos/51')) return mockResponse({ status: 500, json: { detail: 'github down' } })
      if (url.includes('/projects')) return mockResponse({ json: [] })
      if (url.includes('/github/accounts')) return mockResponse({ json: [account({ repos: tracked })] })
      return mockResponse(url.includes('/auth/me') ? authMe : { json: {} })
    })
    const deletes = (id: number) => mock.mock.calls.filter(([url, init]) => String(url).includes(`/repos/${id}`) && init?.method === 'DELETE').length
    const { user } = renderWithUser(<GitHubPanel />)
    await waitFor(() => expect(screen.getByText('octocat/world')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: 'Add repo' }))
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByText('octocat/hello')
    await user.click(within(dialog).getByRole('button', { name: 'None' }))
    await user.click(within(dialog).getByRole('button', { name: 'Remove 2 repos' }))
    expect(await within(dialog).findByText('github down')).toBeInTheDocument()

    await user.click(await within(dialog).findByRole('button', { name: 'Remove 1 repo' }))
    await waitFor(() => expect(deletes(51)).toBe(2))
    expect(deletes(50)).toBe(1)
  })
})


it('bypasses the repository cache when explicitly refreshed', async () => {
  const mock = mockFetchRoutes({
    '/github/accounts/4/available-repos?refresh=true': { json: [availRepo()] },
    '/github/accounts/4/available-repos': { json: [] },
    ...routes([account()]),
  })
  const { user } = renderWithUser(<GitHubPanel />)
  await user.click(await screen.findByRole('button', { name: 'Add repo' }))
  expect(await screen.findByText('No repositories available')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'Refresh from GitHub' }))
  expect(await screen.findByText('octocat/hello')).toBeInTheDocument()
  expect(mock.mock.calls.some(([url]) => String(url).endsWith('/available-repos?refresh=true'))).toBe(true)
})

describe('GitHubPanel webhook modal', () => {
  const hooked = (overrides = {}) => account({
    webhook_url: 'https://memory.example/github/webhook/4',
    webhook_secret_hint: 'abcd',
    repos: [
      { ...repo, webhook_status: 'missing_permission' },
      { ...repo, id: 51, repo_path: 'octocat/other', webhook_status: 'installed' },
    ],
    ...overrides,
  })

  const openModal = async (accounts: unknown[]) => {
    const mock = mockFetchRoutes({ '/github/accounts/4/webhooks/install': { json: { status: 'queued' } }, ...routes(accounts) })
    const { user } = renderWithUser(<GitHubPanel />)
    await user.click(await screen.findByRole('button', { name: 'Webhook' }))
    return { mock, user, dialog: screen.getByRole('dialog') }
  }

  it.each([
    ['pat', /admin:org_hook.+admin:repo_hook/],
    ['app', /Organization permissions → Webhooks: Read and write.+Repository permissions → Webhooks: Read and write/],
  ])("lists each repo's webhook status and the permission a %s account needs", async (auth_type, permission) => {
    const { dialog } = await openModal([hooked({ auth_type })])
    expect(within(dialog).getByText('Missing permission')).toBeInTheDocument()
    expect(within(dialog).getByText('Repo webhook')).toBeInTheDocument()
    expect(within(dialog).getByText(permission)).toBeInTheDocument()
  })

  it('says what install does and installs with a POST', async () => {
    const { mock, user, dialog } = await openModal([hooked()])
    const plan = /^Adds \(or updates\) one webhook pointing at Memory on octocat, if it's an org, covering all its repos, and one on each repo owned by a personal account\. Other webhooks are left alone\. Safe to run again\./
    expect(within(dialog).getByText(plan)).toBeInTheDocument()
    const button = within(dialog).getByRole('button', { name: 'Install webhook' })
    expect(button).toHaveAttribute('title', expect.stringMatching(plan))
    await user.click(button)
    await waitFor(() => {
      const install = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/github/accounts/4/webhooks/install') && (init as RequestInit)?.method === 'POST',
      )
      expect(install).toBeTruthy()
    })
  })

  it('groups owners whatever their case', async () => {
    const mixed = [repo, { ...repo, id: 51, owner: 'OctoCat', repo_path: 'OctoCat/other' }]
    const { dialog } = await openModal([hooked({ repos: mixed })])
    expect(within(dialog).getByText(/^Adds \(or updates\) one webhook pointing at Memory on octocat,/)).toBeInTheDocument()
  })

  it('sums up an org webhook as one row instead of one per repo', async () => {
    const covered = [{ ...repo, webhook_status: 'org_hook' }, { ...repo, id: 51, repo_path: 'octocat/other', webhook_status: 'org_hook' }]
    const { dialog } = await openModal([hooked({ auth_type: 'app', repos: covered })])
    expect(within(dialog).getByText('octocat org')).toBeInTheDocument()
    expect(within(dialog).getByText(/covers 2 tracked repos/)).toBeInTheDocument()
    expect(within(dialog).queryByText('octocat/other')).not.toBeInTheDocument()
  })

  it('says why install is disabled for an account with no repos', async () => {
    const { dialog } = await openModal([hooked({ repos: [] })])
    const button = within(dialog).getByRole('button', { name: 'Install webhook' })
    expect(button).toBeDisabled()
    expect(button).toHaveAttribute('title', expect.stringMatching(/No tracked repos/))
    expect(within(dialog).getByText(/tracks no repos/)).toBeInTheDocument()
  })
})

describe('GitHubPanel account push badge', () => {
  const at = (hoursAgo: number) => new Date(Date.now() - hoursAgo * 3600_000).toISOString()

  it.each([
    ['no secret', { webhook_secret_hint: null }, [{ webhook_status: 'org_hook' }], 'No webhook'],
    ['nothing installed', {}, [{ webhook_status: null }], 'No webhook'],
    ['a hand-made hook delivering', {}, [{ webhook_status: null, last_event_at: at(1) }], 'Webhook active'],
    ['an org hook', {}, [{ webhook_status: 'org_hook', last_event_at: at(1) }], 'Webhook active'],
    ['a failed install', {}, [{ webhook_status: 'org_hook' }, { webhook_status: 'missing_permission' }], 'Webhook error'],
    ['a quiet hook', { push_stale: true }, [{ webhook_status: 'installed', last_event_at: at(48) }], 'No recent events'],
    ['a hand-made hook gone quiet', { push_stale: true }, [{ webhook_status: null, last_event_at: at(48) }], 'No recent events'],
    ['missed events', {}, [{ webhook_status: 'installed', push_missing_since: at(5), push_last_miss_at: at(1) }], 'Missing events'],
  ])('labels an account with %s', async (_name, fields, repoFields, label) => {
    const repos = repoFields.map((f, i) => ({ ...repo, id: 50 + i, repo_path: `octocat/r${i}`, push_stale: false, ...f }))
    mockFetchRoutes(routes([account({ webhook_secret_hint: 'abcd', push_stale: false, repos, ...fields })]))
    renderWithUser(<GitHubPanel />)
    const row = (await screen.findByText('octocat/r0')).closest('ul')!.closest('li')!
    expect(within(row).getAllByText(label)[0]).toBeInTheDocument()
  })
})

describe('GitHubPanel sync status', () => {
  it.each([
    [false, 'Sync failing', /^Sync failing: No access$/],
    [true, 'Sync incomplete', /^Sync incomplete: No access$/],
  ])('tells a repo stored without some fields (%s) from a failing one', async (sync_incomplete, badge, error) => {
    mockFetchRoutes(routes([account({ repos: [{ ...repo, sync_error: 'No access', sync_failing_since: null, sync_incomplete }] })]))
    renderWithUser(<GitHubPanel />)
    const row = (await screen.findByText('octocat/hello')).closest('li')!
    expect(within(row).getByText(badge)).toBeInTheDocument()
    expect(within(row).getByText(error)).toBeInTheDocument()
  })
})

describe('GitHubPanel push health', () => {
  const missed = { ...repo, webhook_status: 'installed', push_missing_since: '2026-11-04T12:00:00Z', push_last_miss_at: '2026-11-05T09:00:00Z' }
  const healthy = { ...repo, id: 51, repo_path: 'octocat/other', webhook_status: 'installed', push_missing_since: null, push_stale: false }

  it('flags a repo whose webhook missed events, and its account, with a reinstall action', async () => {
    const mock = mockFetchRoutes({ '/github/accounts/4/webhooks/install': { json: { status: 'queued' } }, ...routes([account({ webhook_secret_hint: 'abcd', repos: [missed, healthy] })]) })
    const { user } = renderWithUser(<GitHubPanel />)
    await screen.findByText('octocat/hello')
    expect(screen.getAllByText('Missing events')).toHaveLength(2)  // the account and the one repo
    const repoMarker = within(screen.getByText('octocat/hello').closest('li')!).getByText('Missing events')
    expect(repoMarker.closest('[title]')).toHaveAttribute('title', expect.stringMatching(/^Push missed events since .+; last miss .+secret was rotated outside Memory/))
    expect(screen.getByText(/Polling found changes to octocat\/hello that its webhook never delivered/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Reinstall webhooks' }))
    await waitFor(() => {
      const install = mock.mock.calls.find(
        ([url, init]) => String(url).includes('/github/accounts/4/webhooks/install') && (init as RequestInit)?.method === 'POST',
      )
      expect(install).toBeTruthy()
    })
  })

  it('shows no marker while push delivers, and a muted hint when it has gone quiet', async () => {
    mockFetchRoutes(routes([account({ repos: [healthy, { ...healthy, id: 52, repo_path: 'octocat/quiet', push_stale: true }] })]))
    renderWithUser(<GitHubPanel />)
    await screen.findByText('octocat/quiet')
    expect(screen.queryByText('Missing events')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Reinstall webhooks' })).not.toBeInTheDocument()
    expect(screen.getAllByText('No recent push events')).toHaveLength(1)
  })
})
