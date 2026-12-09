import { act, useEffect, useState } from 'react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { ALL_MODULES, render, screen, waitFor, userEvent, within } from '@/test/utils'

// --- Hook mocks (drive auth/oauth state) ---
const authState = {
  isAuthenticated: false,
  isLoading: false,
  logout: vi.fn(),
  checkAuth: vi.fn(async () => true),
  user: { id: 1, name: 'Ada', email: 'a@b.c', user_type: 'human', scopes: ['*'], modules: [...ALL_MODULES] },
  hasScope: vi.fn((_scope: string): boolean => true),
}
const oauthState = {
  error: null as string | null,
  startOAuth: vi.fn(),
  handleCallback: vi.fn(async () => true),
  clearError: vi.fn(),
}

// Lets a test change authState and re-render with an ordinary state update, as useAuth's own do.
const authListeners = new Set<() => void>()
const notifyAuth = () => authListeners.forEach(listener => listener())
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => {
    const [, setVersion] = useState(0)
    useEffect(() => {
      const listener = () => setVersion(v => v + 1)
      authListeners.add(listener)
      return () => { authListeners.delete(listener) }
    }, [])
    return authState
  },
}))
vi.mock('@/hooks/useOAuth', () => ({ useOAuth: () => oauthState }))
const getNeedsAccount = vi.fn(async () => false)
vi.mock('@/hooks/useSetup', () => ({ getNeedsAccount: () => getNeedsAccount() }))
vi.mock('@/components/setup/SetupWizard', () => ({ SetupWizard: () => <div>SETUP_WIZARD</div> }))

// Stub the heavy / unrelated screens so we only assert routing.
vi.mock('@/components', () => ({
  Loading: () => <div>LOADING</div>,
  LoginPrompt: ({ onLogin }: { onLogin: () => void }) => (
    <button onClick={onLogin}>LOGIN_PROMPT</button>
  ),
  AuthError: ({ error, onRetry }: { error: string; onRetry: () => void }) => (
    <div>
      <span>AUTH_ERROR:{error}</span>
      <button onClick={onRetry}>RETRY</button>
    </div>
  ),
  Dashboard: () => <div>DASHBOARD</div>,
  Search: () => <div>SEARCH</div>,
  Sources: () => <div>SOURCES</div>,
  Calendar: () => <div>CALENDAR</div>,
  Tasks: () => <div>TASKS</div>,
  Deadlines: () => <div>DEADLINES</div>,
  NotesPage: () => <div>NOTES</div>,
  Jobs: () => <div>JOBS</div>,
  CeleryOverview: () => <div>CELERY</div>,
  ReportsPage: () => <div>REPORTS</div>,
  ForgotPassword: () => <div>FORGOT_PASSWORD</div>,
  ResetPassword: () => <div>RESET_PASSWORD</div>,
}))
vi.mock('@/components/polls', () => ({
  PollList: () => <div>POLL_LIST</div>,
  PollCreate: () => <div>POLL_CREATE</div>,
  PollEdit: () => <div>POLL_EDIT</div>,
  PollRespond: () => <div>POLL_RESPOND</div>,
  PollResults: () => <div>POLL_RESULTS</div>,
}))
vi.mock('@/components/users', () => ({
  UserSettings: () => <div>SETTINGS</div>,
  UserManagement: () => <div>USER_MGMT</div>,
}))
vi.mock('@/components/people', () => ({ PeopleManagement: () => <div>PEOPLE</div> }))
vi.mock('@/components/projects/Projects', () => ({ default: () => <div>PROJECTS</div> }))
vi.mock('@/components/teams/Teams', () => ({ default: () => <div>TEAMS</div> }))
vi.mock('@/components/metrics/Metrics', () => ({ default: () => <div>METRICS</div> }))
vi.mock('@/components/usage/Usage', () => ({ default: () => <div>USAGE</div> }))

import App from './App'

const setPath = (path: string) => window.history.pushState({}, '', path)

beforeEach(() => {
  authState.isAuthenticated = false
  authState.isLoading = false
  authState.hasScope = vi.fn(() => true)
  authState.user.modules = [...ALL_MODULES]
  authState.logout = vi.fn()
  authState.checkAuth = vi.fn(async () => true)
  oauthState.error = null
  oauthState.startOAuth = vi.fn()
  oauthState.handleCallback = vi.fn(async () => true)
  oauthState.clearError = vi.fn()
  getNeedsAccount.mockResolvedValue(false)
  sessionStorage.clear()
  setPath('/login')
})

describe('App routing & auth', () => {
  it('shows Loading while auth resolves', () => {
    authState.isLoading = true
    render(<App />)
    expect(screen.getByText('LOADING')).toBeInTheDocument()
  })

  it('shows the AuthError screen when OAuth errored', () => {
    oauthState.error = 'boom'
    render(<App />)
    expect(screen.getByText('AUTH_ERROR:boom')).toBeInTheDocument()
  })

  it('retrying an auth error clears and restarts OAuth', async () => {
    oauthState.error = 'boom'
    const user = userEvent.setup()
    render(<App />)
    await user.click(screen.getByText('RETRY'))
    expect(oauthState.clearError).toHaveBeenCalled()
    expect(oauthState.startOAuth).toHaveBeenCalled()
  })

  it('renders the login prompt when unauthenticated on /login', () => {
    setPath('/login')
    render(<App />)
    expect(within(screen.getByRole('main')).getByText('LOGIN_PROMPT')).toBeInTheDocument()
  })

  it('sends visitors of a server with no account yet to setup', async () => {
    getNeedsAccount.mockResolvedValue(true)
    setPath('/dashboard')
    render(<App />)
    await waitFor(() => expect(screen.getByText('SETUP_WIZARD')).toBeInTheDocument())
  })

  it('redirects unauthenticated users from a protected route to login', async () => {
    setPath('/dashboard')
    render(<App />)
    await waitFor(() => expect(screen.getByText('LOGIN_PROMPT')).toBeInTheDocument())
    expect(screen.queryByText('DASHBOARD')).not.toBeInTheDocument()
  })

  it('renders the dashboard for an authenticated user', () => {
    authState.isAuthenticated = true
    setPath('/dashboard')
    render(<App />)
    expect(screen.getByText('DASHBOARD')).toBeInTheDocument()
  })

  it('redirects an authenticated user from login to dashboard', async () => {
    authState.isAuthenticated = true
    setPath('/login')
    render(<App />)
    await waitFor(() => expect(screen.getByText('DASHBOARD')).toBeInTheDocument())
  })

  it('logs out and redirects when navigating to /logout', async () => {
    authState.isAuthenticated = true
    setPath('/logout')
    render(<App />)
    await waitFor(() => expect(authState.logout).toHaveBeenCalled())
  })

  it('allows the public poll respond route without auth', () => {
    setPath('/polls/respond/my-slug')
    render(<App />)
    expect(within(screen.getByRole('main')).getByText('POLL_RESPOND')).toBeInTheDocument()
  })

  it.each([
    ['/forgot-password', 'FORGOT_PASSWORD'],
    ['/reset-password', 'RESET_PASSWORD'],
  ])('allows %s without auth', (path, marker) => {
    setPath(path)
    render(<App />)
    expect(within(screen.getByRole('main')).getByText(marker)).toBeInTheDocument()
  })

  it.each([
    [false, 0],
    [true, 1],
  ])('renders poll results (signed in: %s) with %i app shell', (signedIn, shells) => {
    authState.isAuthenticated = signedIn
    setPath('/polls/results/my-slug')
    render(<App />)
    expect(within(screen.getByRole('main')).getByText('POLL_RESULTS')).toBeInTheDocument()
    expect(screen.queryAllByRole('navigation', { name: 'Sections' })).toHaveLength(shells)
  })

  it.each([
    ['/celery', 'admin', 'CELERY'],
    ['/users', 'admin:users', 'USER_MGMT'],
    ['/people', 'people', 'PEOPLE'],
  ])('tells a user without its scope that %s needs %s, instead of redirecting', (path, scope, marker) => {
    authState.isAuthenticated = true
    authState.hasScope = vi.fn((s) => s !== scope && s !== 'admin')
    setPath(path)
    render(<App />)
    expect(screen.getByText(/You don't have access to this page/)).toHaveTextContent(`needs the ${scope} scope`)
    expect(screen.queryByText(marker)).not.toBeInTheDocument()
    expect(window.location.pathname).toBe(path)
  })

  it('says an unknown page was not found, inside the app', () => {
    authState.isAuthenticated = true
    setPath('/agent')
    render(<App />)
    expect(screen.getByRole('heading', { level: 1, name: 'Page not found' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Go to the dashboard' })).toHaveAttribute('href', '/dashboard')
    expect(screen.getByRole('navigation', { name: 'Sections' })).toBeInTheDocument()
  })

  it.each([['/'], ['/agent']])('sends a signed-out visitor of %s to login', async (path) => {
    setPath(path)
    render(<App />)
    expect(await screen.findByText('LOGIN_PROMPT')).toBeInTheDocument()
  })

  it('sends a signed-in visitor of / to the dashboard', async () => {
    authState.isAuthenticated = true
    setPath('/')
    render(<App />)
    expect(await screen.findByText('DASHBOARD')).toBeInTheDocument()
  })

  it('renders celery for an admin', () => {
    authState.isAuthenticated = true
    authState.hasScope = vi.fn(() => true)
    setPath('/celery')
    render(<App />)
    expect(screen.getByText('CELERY')).toBeInTheDocument()
  })

  it.each([
    ['/teams', 'teams', 'TEAMS'],
    ['/projects', 'teams', 'PROJECTS'],
  ])('explains that %s needs %s while it is off', (path, module, marker) => {
    authState.isAuthenticated = true
    authState.user.modules = [...ALL_MODULES].filter(m => m !== module)
    setPath(path)
    render(<App />)
    expect(screen.getByText(/module, which is off on this server/)).toHaveTextContent(`This page needs the ${module} module, which is off on this server. Turn it on in Server settings.`)
    expect(screen.getByRole('link', { name: 'Open Server settings' })).toHaveAttribute('href', '/server-settings')
    expect(screen.queryByText(marker)).not.toBeInTheDocument()
  })

  it('tells a non-admin to ask an admin when a module is off', () => {
    authState.isAuthenticated = true
    authState.hasScope = vi.fn(() => false)
    authState.user.modules = []
    setPath('/teams')
    render(<App />)
    expect(screen.getByText(/Ask an admin to turn it on/)).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Open Server settings' })).not.toBeInTheDocument()
  })

  it.each([
    ['/teams', 'teams', 'TEAMS'],
    ['/projects', 'teams', 'PROJECTS'],
  ])('renders %s while %s is on', (path, module, marker) => {
    authState.isAuthenticated = true
    authState.user.modules = [module]
    setPath(path)
    render(<App />)
    expect(screen.getByText(marker)).toBeInTheDocument()
  })

  // The OAuth redirect lands on /?code=...: useAuth's own check finds no session and
  // sends the visitor to /login before the code exchange signs them in.
  const signInViaCallback = async () => {
    let finishExchange = () => {}
    oauthState.handleCallback = vi.fn(() => new Promise<boolean>(resolve => { finishExchange = () => resolve(true) }))
    authState.checkAuth = vi.fn(async () => {
      authState.isAuthenticated = true
      notifyAuth()
      return true
    })
    authState.isLoading = true
    setPath('/?code=abc123')
    render(<App />)
    act(() => {
      authState.isLoading = false
      notifyAuth()
    })
    await screen.findByText('LOGIN_PROMPT')
    finishExchange()
  }

  it('returns to the page a signed-out visitor asked for once they sign in', async () => {
    setPath('/tasks?filter=open')
    const signedOut = render(<App />)
    await waitFor(() => expect(screen.getByText('LOGIN_PROMPT')).toBeInTheDocument())
    signedOut.unmount()

    await signInViaCallback()

    await waitFor(() => expect(screen.getByText('TASKS')).toBeInTheDocument())
    expect(window.location.pathname + window.location.search).toBe('/tasks?filter=open')
  })

  it.each(['//evil.example/x', '/\\evil.example/x', 'https://evil.example/x', '/login?next=x', '/logout'])(
    'ignores a stored destination it must not follow (%s)',
    async destination => {
      sessionStorage.setItem('memory:return-to', destination)

      await signInViaCallback()

      await waitFor(() => expect(screen.getByText('DASHBOARD')).toBeInTheDocument())
      expect(window.location.pathname).toBe('/dashboard')
    },
  )

  it('completes OAuth callback and redirects to dashboard when ?code present', async () => {
    setPath('/login?code=abc123')
    render(<App />)
    await waitFor(() => expect(oauthState.handleCallback).toHaveBeenCalled())
    await waitFor(() => expect(authState.checkAuth).toHaveBeenCalled())
  })
})
