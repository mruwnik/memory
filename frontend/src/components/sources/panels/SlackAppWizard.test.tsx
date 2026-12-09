import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { fireEvent, renderWithUser, screen, waitFor } from '@/test/utils'

const createApp = vi.fn()
const updateApp = vi.fn()
const getApp = vi.fn()
const setClientSecret = vi.fn()
const setSigningSecret = vi.fn()
const issueWizardNonce = vi.fn()
const issueOAuthState = vi.fn()
const getWizardStatus = vi.fn()

vi.mock('../../../hooks/useSlackWizard', () => ({
  useSlackWizard: () => ({
    createApp,
    updateApp,
    getApp,
    setClientSecret,
    setSigningSecret,
    issueWizardNonce,
    issueOAuthState,
    getWizardStatus,
  }),
}))

vi.mock('../../../hooks/useAuth', () => ({
  useAuth: () => ({ user: { id: 42, name: 'Tester', email: 't@e.com' } }),
}))

import { MESSAGE_HINT_AFTER_MS, POLL_INTERVAL_MS, URL_HINT_AFTER_MS, SlackAppWizard } from './SlackAppWizard'
import type { SlackAppResponse } from '../../../hooks/useSlackWizard'

const app = (over: Partial<SlackAppResponse> = {}): SlackAppResponse => ({
  id: 5,
  client_id: 'cid-123',
  name: 'My App',
  setup_state: 'draft',
  is_active: true,
  is_owner: true,
  client_secret_configured: false,
  signing_secret_configured: false,
  authorize_url: 'https://slack.com/oauth/v2/authorize',
  token_url: 'https://slack.com/api/oauth.v2.access',
  api_base_url: 'https://slack.com/api',
  last_event_at: null,
  created_by_user_id: 42,
  created_at: null,
  updated_at: null,
  ...over,
})

const nonce = {
  nonce: 'n1',
  callback_url: 'https://app.example.com/slack/callback/5',
  events_url: 'https://app.example.com/slack/events/5',
}

beforeEach(() => {
  vi.clearAllMocks()
  createApp.mockResolvedValue(app())
  updateApp.mockResolvedValue(app())
  getApp.mockResolvedValue(app())
  setClientSecret.mockResolvedValue(app({ client_secret_configured: true }))
  setSigningSecret.mockResolvedValue(app({ signing_secret_configured: true }))
  issueWizardNonce.mockResolvedValue(nonce)
  issueOAuthState.mockResolvedValue('signed-state')
  getWizardStatus.mockResolvedValue({ setup_state: 'draft', has_credentials: false })
})

afterEach(() => {
  vi.useRealTimers()
})

describe('SlackAppWizard - initial step', () => {
  it('starts on the register step with a 7-step progress label', () => {
    renderWithUser(<SlackAppWizard onCancel={vi.fn()} />)
    expect(screen.getByText('Step 1 of 7')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Create app' })).toBeInTheDocument()
  })

  it('derives the starting step from an initial app setup_state', () => {
    renderWithUser(<SlackAppWizard initialApp={app({ setup_state: 'live' })} onCancel={vi.fn()} />)
    expect(screen.getByText(/configured and live/)).toBeInTheDocument()
    expect(screen.getByText('Step 7 of 7')).toBeInTheDocument()
  })

  it.each([
    ['no client secret', app({ client_secret_configured: false }), /Paste the Client Secret/, 'Step 2 of 7'],
    ['no signing secret', app({ client_secret_configured: true }), /Paste the Signing Secret/, 'Step 4 of 7'],
    ['unverified events URL', app({ client_secret_configured: true, signing_secret_configured: true }), nonce.events_url, 'Step 5 of 7'],
    ['no message yet', app({ setup_state: 'signing_verified' }), /channel the bot has joined/, 'Step 6 of 7'],
  ])('resumes an app with %s at that step', async (_label, initialApp, text, step) => {
    renderWithUser(<SlackAppWizard initialApp={initialApp} onCancel={vi.fn()} />)
    expect(await screen.findByText(text)).toBeInTheDocument()
    expect(screen.getByText(step)).toBeInTheDocument()
  })

  it('validates that both name and client_id are required', async () => {
    const { user } = renderWithUser(<SlackAppWizard onCancel={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Create app' }))
    expect(await screen.findByText('Display name and client ID are required')).toBeInTheDocument()
    expect(createApp).not.toHaveBeenCalled()
  })

  it.each([
    ['register', null, true],
    ['client-secret', app(), true],
    ['oauth', app({ client_secret_configured: true }), false],
    ['signing-secret', app({ client_secret_configured: true }), true],
    ['events-url', app({ client_secret_configured: true, signing_secret_configured: true }), true],
    ['test-message', app({ setup_state: 'signing_verified' }), true],
  ])('offers Cancel on the %s step', async (_step, initialApp, connected) => {
    const onCancel = vi.fn()
    const { user } = renderWithUser(<SlackAppWizard initialApp={initialApp} initialAppConnected={connected} onCancel={onCancel} />)
    await user.click(await screen.findByRole('button', { name: 'Cancel' }))
    expect(onCancel).toHaveBeenCalledTimes(1)
  })

  it.each(['draft', 'live'] as const)('resumes a %s app with no workspace at the OAuth step, with its redirect URL', async (setup_state) => {
    renderWithUser(<SlackAppWizard initialApp={app({ client_secret_configured: true, setup_state })} initialAppConnected={false} onCancel={vi.fn()} />)
    expect(await screen.findByText(nonce.callback_url)).toBeInTheDocument()
    expect(screen.getByText('Step 3 of 7')).toBeInTheDocument()
  })

  it('reconnecting a live app finishes once OAuth completes', async () => {
    const live = app({ client_secret_configured: true, signing_secret_configured: true, setup_state: 'live' })
    getApp.mockResolvedValue(live)
    renderWithUser(<SlackAppWizard initialApp={live} initialAppConnected={false} onCancel={vi.fn()} />)
    await screen.findByRole('button', { name: 'Authorize workspace' })

    const channel = new BroadcastChannel('slack-oauth-42')
    channel.postMessage({ type: 'oauth-complete' })
    channel.close()

    expect(await screen.findByText(/configured and live/)).toBeInTheDocument()
  })
})

describe('SlackAppWizard - register -> client-secret -> oauth', () => {
  it('creates the app and advances to the client-secret step', async () => {
    const { user } = renderWithUser(<SlackAppWizard onCancel={vi.fn()} />)
    await user.type(screen.getByPlaceholderText("My team's Slack"), 'Acme')
    await user.type(screen.getByPlaceholderText('1234567890.1234567890'), 'cid-9')
    await user.click(screen.getByRole('button', { name: 'Create app' }))

    await waitFor(() => expect(createApp).toHaveBeenCalledWith({ name: 'Acme', client_id: 'cid-9' }))
    expect(await screen.findByText("Paste the Client Secret from Slack's \"Basic Information\" page.")).toBeInTheDocument()
    expect(screen.getByText('Step 2 of 7')).toBeInTheDocument()
  })

  it('sends the advanced Slack-compatible URLs when given', async () => {
    const { user } = renderWithUser(<SlackAppWizard onCancel={vi.fn()} />)
    await user.type(screen.getByPlaceholderText("My team's Slack"), 'Acme')
    await user.type(screen.getByPlaceholderText('1234567890.1234567890'), 'cid-9')
    await user.click(screen.getByText('Advanced'))
    await user.type(screen.getByLabelText('Authorize URL'), 'https://chat.example.com/oauth/v2/authorize')
    await user.type(screen.getByLabelText('Token URL'), 'https://chat.example.com/api/oauth.v2.access')
    await user.type(screen.getByLabelText('API base URL'), 'https://chat.example.com/api')
    await user.click(screen.getByRole('button', { name: 'Create app' }))

    await waitFor(() => expect(createApp).toHaveBeenCalledWith({
      name: 'Acme',
      client_id: 'cid-9',
      authorize_url: 'https://chat.example.com/oauth/v2/authorize',
      token_url: 'https://chat.example.com/api/oauth.v2.access',
      api_base_url: 'https://chat.example.com/api',
    }))
  })

  it('shows an error if app creation fails', async () => {
    createApp.mockRejectedValueOnce(new Error('client_id taken'))
    const { user } = renderWithUser(<SlackAppWizard onCancel={vi.fn()} />)
    await user.type(screen.getByPlaceholderText("My team's Slack"), 'Acme')
    await user.type(screen.getByPlaceholderText('1234567890.1234567890'), 'cid-9')
    await user.click(screen.getByRole('button', { name: 'Create app' }))

    expect(await screen.findByText('client_id taken')).toBeInTheDocument()
  })

  it('requires a non-empty client secret', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))
    expect(await screen.findByText('Client secret is required')).toBeInTheDocument()
    expect(setClientSecret).not.toHaveBeenCalled()
  })

  it('stores the client secret, issues a nonce, and advances to oauth showing the callback url', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    const input = document.querySelector('input[type="password"]') as HTMLInputElement
    await user.type(input, 'super-secret')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    await waitFor(() => expect(setClientSecret).toHaveBeenCalledWith(5, 'super-secret'))
    expect(issueWizardNonce).toHaveBeenCalledWith(5)
    expect(await screen.findByText(nonce.callback_url)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Authorize workspace' })).toBeInTheDocument()
  })
})

describe('SlackAppWizard - oauth redirect', () => {
  it('mints an oauth state and opens the Slack authorize URL in a popup', async () => {
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)

    // advance to oauth
    const input = document.querySelector('input[type="password"]') as HTMLInputElement
    await user.type(input, 'sec')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))
    await screen.findByRole('button', { name: 'Authorize workspace' })

    await user.click(screen.getByRole('button', { name: 'Authorize workspace' }))
    await waitFor(() => expect(issueOAuthState).toHaveBeenCalledWith(5))
    expect(openSpy).toHaveBeenCalledTimes(1)
    const url = (await screen.findByRole('link', { name: 'Open Slack authorization (opens in a new tab)' })).getAttribute('href')!
    expect(url).toContain('https://slack.com/oauth/v2/authorize?')
    expect(url).toContain('client_id=cid-123')
    expect(url).toContain('state=signed-state')
    openSpy.mockRestore()
  })

  it.each([
    ['https://slack.com/oauth/v2/authorize', true],
    ['https://chat.example.com/oauth/v2/authorize', false],
  ])('builds the authorize URL from %s, asking for bot scopes only from Slack', async (authorizeUrl, botScopes) => {
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
    setClientSecret.mockResolvedValue(app({ authorize_url: authorizeUrl, client_secret_configured: true }))
    const { user } = renderWithUser(<SlackAppWizard initialApp={app({ authorize_url: authorizeUrl })} onCancel={vi.fn()} />)
    const input = document.querySelector('input[type="password"]') as HTMLInputElement
    await user.type(input, 'sec')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))
    await user.click(await screen.findByRole('button', { name: 'Authorize workspace' }))

    const url = new URL((await screen.findByRole('link', { name: 'Open Slack authorization (opens in a new tab)' })).getAttribute('href')!)
    expect(`${url.origin}${url.pathname}`).toBe(authorizeUrl)
    expect(url.searchParams.has('user_scope')).toBe(true)
    expect(url.searchParams.has('scope')).toBe(botScopes)
    openSpy.mockRestore()
  })

  it('opens the popup during the click and points it at Slack once the state is minted', async () => {
    const popup = { location: { href: '' }, close: vi.fn() }
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => popup as unknown as Window)
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    const input = document.querySelector('input[type="password"]') as HTMLInputElement
    await user.type(input, 'sec')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))
    await user.click(await screen.findByRole('button', { name: 'Authorize workspace' }))

    expect(openSpy).toHaveBeenCalledWith('', '_blank', expect.any(String))
    await waitFor(() => expect(popup.location.href).toContain('state=signed-state'))
    expect(screen.queryByText(/blocked the popup/)).not.toBeInTheDocument()
    openSpy.mockRestore()
  })
})

// Drive the wizard from the client-secret step through OAuth to the signing-secret
// step by posting an `oauth-complete` event on the per-user BroadcastChannel.
const advanceToSigningSecret = async (user: ReturnType<typeof renderWithUser>['user']) => {
  const input = document.querySelector('input[type="password"]') as HTMLInputElement
  await user.type(input, 'sec')
  await user.click(screen.getByRole('button', { name: 'Save and continue' }))
  await screen.findByRole('button', { name: 'Authorize workspace' })

  const channel = new BroadcastChannel('slack-oauth-42')
  channel.postMessage({ type: 'oauth-complete' })
  channel.close()
  await screen.findByText("Paste the Signing Secret from Slack's \"Basic Information\" page.")
}

describe('SlackAppWizard - signing-secret -> events-url', () => {
  it('advances to the signing-secret step after OAuth completes', async () => {
    getApp.mockResolvedValue(app({ client_secret_configured: true }))
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    await advanceToSigningSecret(user)
    expect(screen.getByText('Step 4 of 7')).toBeInTheDocument()
  })

  it('requires a non-empty signing secret', async () => {
    getApp.mockResolvedValue(app({ client_secret_configured: true }))
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    await advanceToSigningSecret(user)

    await user.click(screen.getByRole('button', { name: 'Save and continue' }))
    expect(await screen.findByText('Signing secret is required')).toBeInTheDocument()
    expect(setSigningSecret).not.toHaveBeenCalled()
  })

  it('stores the signing secret, re-issues a nonce, and advances to events-url', async () => {
    getApp.mockResolvedValue(app({ client_secret_configured: true }))
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    await advanceToSigningSecret(user)

    const signingInput = document.querySelector('input[type="password"]') as HTMLInputElement
    await user.type(signingInput, 'sign-me')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    await waitFor(() => expect(setSigningSecret).toHaveBeenCalledWith(5, 'sign-me'))
    expect(await screen.findByText(nonce.events_url)).toBeInTheDocument()
    expect(screen.getByText('Step 5 of 7')).toBeInTheDocument()
  })
})

describe('SlackAppWizard - test message', () => {
  it('asks for a message in a channel the bot has joined and waits for it to switch events on', () => {
    renderWithUser(<SlackAppWizard initialApp={app({ setup_state: 'signing_verified' })} onCancel={vi.fn()} />)
    expect(screen.getByText('Step 6 of 7')).toBeInTheDocument()
    expect(screen.getByText(/channel the bot has joined/)).toBeInTheDocument()
    expect(screen.getByText(/first message .* switches events on/)).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for your message')
  })

  it('names the usual causes once the message has been awaited a while', async () => {
    vi.useFakeTimers()
    getWizardStatus.mockResolvedValue({ setup_state: 'signing_verified', has_credentials: true })
    renderWithUser(<SlackAppWizard initialApp={app({ setup_state: 'signing_verified' })} onCancel={vi.fn()} />)

    await vi.advanceTimersByTimeAsync(MESSAGE_HINT_AFTER_MS - 1)
    expect(screen.queryByText(/message\.channels/)).not.toBeInTheDocument()

    await vi.advanceTimersByTimeAsync(1)
    expect(screen.getByText(/isn't in that channel/)).toBeInTheDocument()
    expect(screen.getByText(/message\.channels/)).toBeInTheDocument()
  })

  it('copies the suggested message and says so', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app({ setup_state: 'signing_verified' })} onCancel={vi.fn()} />)
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    await user.click(screen.getByRole('button', { name: 'Copy message' }))
    expect(writeText).toHaveBeenCalledWith(expect.stringMatching(/\S/))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
  })

  it('submits a step with Enter', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    await user.type(document.querySelector('input[type="password"]') as HTMLInputElement, 'super-secret{Enter}')
    await waitFor(() => expect(setClientSecret).toHaveBeenCalledWith(5, 'super-secret'))
  })
})

describe('SlackAppWizard - Slack-compatible server', () => {
  const proxied = (over: Partial<SlackAppResponse> = {}) => app({ authorize_url: 'https://chat.example.com/slack/oauth/v2/authorize', ...over })

  const SLACK_INSTRUCTIONS = /api\.slack\.com|Slack's|Subscribe|bot/

  it.each([
    ['client-secret', proxied(), true, /chat\.example\.com/],
    ['oauth', proxied({ client_secret_configured: true }), false, /chat\.example\.com/],
    ['signing-secret', proxied({ client_secret_configured: true }), true, /chat\.example\.com/],
    ['events-url', proxied({ client_secret_configured: true, signing_secret_configured: true }), true, /chat\.example\.com/],
    ['test-message', proxied({ setup_state: 'signing_verified' }), true, /Post a message/],
  ])('the %s step sends the user to the server that issued the client ID, not to Slack', async (_step, initialApp, connected, shown) => {
    renderWithUser(<SlackAppWizard initialApp={initialApp} initialAppConnected={connected} onCancel={vi.fn()} />)
    expect((await screen.findAllByText(shown))[0]).toBeInTheDocument()
    expect(screen.getByRole('dialog').textContent).not.toMatch(SLACK_INSTRUCTIONS)
  })

  it('the register step asks for the client ID from the server named in the authorize URL', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={proxied()} onCancel={vi.fn()} />)
    await user.click(await screen.findByRole('button', { name: 'Back' }))
    expect(await screen.findByText(/chat\.example\.com/)).toBeInTheDocument()
    expect(screen.getByRole('dialog').textContent).not.toMatch(SLACK_INSTRUCTIONS)
  })
})

describe('SlackAppWizard - polling transitions', () => {
  it('advances events-url -> test-message when status becomes signing_verified', async () => {
    getApp.mockResolvedValue(app({ client_secret_configured: true }))
    getWizardStatus.mockResolvedValue({ setup_state: 'signing_verified', has_credentials: true })

    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    await advanceToSigningSecret(user)
    const signingInput = document.querySelector('input[type="password"]') as HTMLInputElement
    await user.type(signingInput, 'sign-me')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))
    await screen.findByText(nonce.events_url)

    // Polling on the events-url step should detect signing_verified and advance.
    await screen.findByText(/channel the bot has joined/, {}, { timeout: 4000 })
    expect(screen.getByText('Step 6 of 7')).toBeInTheDocument()
  })

  it('finishes from the events-url step when the app went live before the poll saw it verified', async () => {
    vi.useFakeTimers()
    getWizardStatus.mockResolvedValue({ setup_state: 'live', has_credentials: true })
    getApp.mockResolvedValue(app({ setup_state: 'live' }))

    renderWithUser(<SlackAppWizard initialApp={app({ client_secret_configured: true, signing_secret_configured: true })} onCancel={vi.fn()} />)

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await vi.waitFor(() => expect(screen.getByText(/configured and live/)).toBeInTheDocument())
  })

  it('shows the done step when the app goes live and completes when the user closes it', async () => {
    vi.useFakeTimers()
    const onComplete = vi.fn()
    getWizardStatus.mockResolvedValue({ setup_state: 'live', has_credentials: true })
    getApp.mockResolvedValue(app({ setup_state: 'live' }))

    renderWithUser(<SlackAppWizard initialApp={app({ setup_state: 'signing_verified' })} onComplete={onComplete} onCancel={vi.fn()} />)

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    await vi.waitFor(() => expect(screen.getByText(/configured and live/)).toBeInTheDocument())
    expect(screen.getByText(/starts paused.*Resume/)).toBeInTheDocument()
    expect(getApp).toHaveBeenCalledWith(5)
    expect(onComplete).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect(onComplete.mock.calls[0][0].setup_state).toBe('live')
  })
})

const verifiedApp = app({ client_secret_configured: true, signing_secret_configured: true, setup_state: 'signing_verified' })

describe('SlackAppWizard - going back', () => {
  it.each([
    ['client-secret', app(), true, 'Step 1 of 7'],
    ['oauth', app({ client_secret_configured: true }), false, 'Step 2 of 7'],
    ['signing-secret', app({ client_secret_configured: true }), true, 'Step 3 of 7'],
    ['events-url', app({ client_secret_configured: true, signing_secret_configured: true }), true, 'Step 4 of 7'],
    ['test-message', verifiedApp, true, 'Step 5 of 7'],
  ])('Back from the %s step shows the step before it', async (_step, initialApp, connected, previous) => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={initialApp} initialAppConnected={connected} onCancel={vi.fn()} />)
    await user.click(await screen.findByRole('button', { name: 'Back' }))
    expect(await screen.findByText(previous)).toBeInTheDocument()
  })

  it.each([
    ['register', null],
    ['done', app({ setup_state: 'live' })],
  ])('offers no Back on the %s step', (_step, initialApp) => {
    renderWithUser(<SlackAppWizard initialApp={initialApp} onCancel={vi.fn()} />)
    expect(screen.queryByRole('button', { name: 'Back' })).not.toBeInTheDocument()
  })

  it('saves changes to the existing app instead of creating another', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} initialAppConnected={false} onCancel={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Back' }))
    const nameInput = screen.getByDisplayValue('My App')
    expect(screen.getByDisplayValue('cid-123')).not.toHaveAttribute('readonly')
    await user.clear(nameInput)
    await user.type(nameInput, 'Renamed')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    await waitFor(() => expect(updateApp).toHaveBeenCalledWith(5, { name: 'Renamed' }))
    expect(createApp).not.toHaveBeenCalled()
    expect(await screen.findByText('Step 2 of 7')).toBeInTheDocument()
  })

  it('sends nothing but the name when an app created this session is saved again unchanged', async () => {
    createApp.mockResolvedValue(app({ name: 'Acme', client_id: 'cid-9' }))
    const { user } = renderWithUser(<SlackAppWizard onCancel={vi.fn()} />)
    await user.type(screen.getByPlaceholderText("My team's Slack"), 'Acme')
    await user.type(screen.getByPlaceholderText('1234567890.1234567890'), 'cid-9')
    await user.click(screen.getByRole('button', { name: 'Create app' }))
    await user.click(await screen.findByRole('button', { name: 'Back' }))
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    await waitFor(() => expect(updateApp).toHaveBeenCalledWith(5, { name: 'Acme' }))
  })

  it("leaves the Advanced URLs empty for an app on Slack's servers", async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} initialAppConnected={false} onCancel={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Back' }))
    await user.click(screen.getByText('Advanced'))

    expect(['Authorize URL', 'Token URL', 'API base URL'].map(label => (screen.getByLabelText(label) as HTMLInputElement).value))
      .toEqual(['', '', ''])
  })

  it('resets a cleared Advanced URL to Slack', async () => {
    const { user } = renderWithUser(
      <SlackAppWizard initialApp={app({ token_url: 'https://chat.example.com/api/oauth.v2.access' })} initialAppConnected={false} onCancel={vi.fn()} />,
    )
    await user.click(screen.getByRole('button', { name: 'Back' }))
    await user.click(screen.getByText('Advanced'))
    await user.clear(screen.getByLabelText('Token URL'))
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    await waitFor(() => expect(updateApp).toHaveBeenCalledWith(5, { name: 'My App', token_url: null }))
  })

  it('keeps the client ID of an app that has been through OAuth', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app({ client_secret_configured: true })} onCancel={vi.fn()} />)
    for (const step of ['Step 3 of 7', 'Step 2 of 7', 'Step 1 of 7']) {
      await user.click(screen.getByRole('button', { name: 'Back' }))
      await screen.findByText(step)
    }
    expect(screen.getByDisplayValue('cid-123')).toHaveAttribute('readonly')
    expect(screen.getByText(/delete this app and register it again/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    await waitFor(() => expect(updateApp).toHaveBeenCalledTimes(1))
    expect(updateApp.mock.calls[0][1]).not.toHaveProperty('client_id')
  })

  it('a connected app continues past OAuth without authorizing again', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app({ client_secret_configured: true })} onCancel={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Back' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    expect(await screen.findByText('Step 4 of 7')).toBeInTheDocument()
  })

  it.each([
    ['client secret', app({ client_secret_configured: true }), false, setClientSecret, 'Step 3 of 7'],
    ['signing secret', app({ client_secret_configured: true, signing_secret_configured: true }), true, setSigningSecret, 'Step 5 of 7'],
  ])('continues past a saved %s without pasting it again', async (_secret, initialApp, connected, setter, current) => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={initialApp} initialAppConnected={connected} onCancel={vi.fn()} />)
    await user.click(await screen.findByRole('button', { name: 'Back' }))
    expect(await screen.findByText(/is saved/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    expect(await screen.findByText(current)).toBeInTheDocument()
    expect(setter).not.toHaveBeenCalled()
  })

  it.each([
    ['events-url', app({ client_secret_configured: true, signing_secret_configured: true }), 'Step 4 of 7'],
    ['test-message', verifiedApp, 'Step 5 of 7'],
  ])('stops polling after going back from the %s step', async (_step, initialApp, previous) => {
    vi.useFakeTimers()
    getWizardStatus.mockResolvedValue({ setup_state: 'live', has_credentials: true })
    renderWithUser(<SlackAppWizard initialApp={initialApp} onCancel={vi.fn()} />)
    await vi.advanceTimersByTimeAsync(0)
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    await vi.advanceTimersByTimeAsync(10_000)

    expect(getWizardStatus).not.toHaveBeenCalled()
    expect(screen.getByText(previous)).toBeInTheDocument()
  })

  it('a verified events URL continues to the test message', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={verifiedApp} onCancel={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Back' }))
    expect(await screen.findByText(nonce.events_url)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    expect(await screen.findByText('Step 6 of 7')).toBeInTheDocument()
  })
})

const oauthApp = app({ client_secret_configured: true })
const eventsApp = app({ client_secret_configured: true, signing_secret_configured: true })

const broadcast = (data: unknown) => {
  const channel = new BroadcastChannel('slack-oauth-42')
  channel.postMessage(data)
  channel.close()
}

describe('SlackAppWizard - OAuth outcomes', () => {
  it('shows why authorization failed and keeps Authorize available', async () => {
    renderWithUser(<SlackAppWizard initialApp={oauthApp} initialAppConnected={false} onCancel={vi.fn()} />)
    await screen.findByText(nonce.callback_url)

    broadcast({ type: 'oauth-failed', reason: 'OAuth error: access_denied' })

    expect(await screen.findByText('OAuth error: access_denied')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Authorize workspace' })).toBeEnabled()
    expect(screen.getByText('Step 3 of 7')).toBeInTheDocument()
  })

  it('says so when the app can\'t be reloaded after OAuth completes', async () => {
    getApp.mockRejectedValue(new Error('Failed to load app'))
    renderWithUser(<SlackAppWizard initialApp={oauthApp} initialAppConnected={false} onCancel={vi.fn()} />)
    await screen.findByText(nonce.callback_url)

    broadcast({ type: 'oauth-complete' })

    expect(await screen.findByText('Failed to load app')).toBeInTheDocument()
  })

  it('advances past OAuth from the status poll when the completion message was missed', async () => {
    vi.useFakeTimers()
    getWizardStatus.mockResolvedValue({ setup_state: 'draft', has_credentials: true })
    getApp.mockResolvedValue(oauthApp)
    renderWithUser(<SlackAppWizard initialApp={oauthApp} initialAppConnected={false} onCancel={vi.fn()} />)

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)

    await vi.waitFor(() => expect(screen.getByText('Step 4 of 7')).toBeInTheDocument())
  })
})

describe('SlackAppWizard - focus', () => {
  it('moves focus to the new step when the old step\'s buttons go away', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={app()} onCancel={vi.fn()} />)
    await user.type(document.querySelector('input[type="password"]') as HTMLInputElement, 'sec')
    await user.click(screen.getByRole('button', { name: 'Save and continue' }))

    await waitFor(() => expect(screen.getByText('Step 3 of 7')).toHaveFocus())
  })
})

describe('SlackAppWizard - resumed URLs', () => {
  it.each([
    ['oauth', oauthApp, false, nonce.callback_url],
    ['events-url', eventsApp, true, nonce.events_url],
  ])('a failed URL request on the %s step offers Retry, Back and Cancel', async (_step, initialApp, connected, url) => {
    issueWizardNonce.mockRejectedValueOnce(new Error('Failed to issue nonce'))
    const { user } = renderWithUser(<SlackAppWizard initialApp={initialApp} initialAppConnected={connected} onCancel={vi.fn()} />)

    expect(await screen.findByText('Failed to issue nonce')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Back' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText(url)).toBeInTheDocument()
  })

  it('keeps a failed URL request on screen while the status poll succeeds', async () => {
    vi.useFakeTimers()
    issueWizardNonce.mockRejectedValueOnce(new Error('Failed to issue nonce'))
    renderWithUser(<SlackAppWizard initialApp={eventsApp} onCancel={vi.fn()} />)

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 2)

    expect(getWizardStatus).toHaveBeenCalled()
    expect(screen.getByText('Failed to issue nonce')).toBeInTheDocument()
  })
})

describe('SlackAppWizard - events URL freshness', () => {
  const fresh = { ...nonce, nonce: 'n2', events_url: 'https://app.example.com/slack/events/5?n=2' }

  it('gets a new events URL on request', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={eventsApp} onCancel={vi.fn()} />)
    await screen.findByText(nonce.events_url)
    issueWizardNonce.mockResolvedValueOnce(fresh)

    await user.click(screen.getByRole('button', { name: 'Get a new URL' }))

    expect(await screen.findByText(fresh.events_url)).toBeInTheDocument()
  })

  it('hands out a new events URL each time the step is entered', async () => {
    const { user } = renderWithUser(<SlackAppWizard initialApp={eventsApp} onCancel={vi.fn()} />)
    await screen.findByText(nonce.events_url)
    issueWizardNonce.mockResolvedValueOnce(fresh)

    await user.click(screen.getByRole('button', { name: 'Back' }))
    await user.click(await screen.findByRole('button', { name: 'Save and continue' }))

    expect(await screen.findByText(fresh.events_url)).toBeInTheDocument()
  })

  it('suggests a new URL when Slack has not verified it after a while', async () => {
    vi.useFakeTimers()
    renderWithUser(<SlackAppWizard initialApp={eventsApp} onCancel={vi.fn()} />)
    await vi.advanceTimersByTimeAsync(0)
    expect(screen.queryByText(/didn't respond/)).not.toBeInTheDocument()

    await vi.advanceTimersByTimeAsync(URL_HINT_AFTER_MS)

    expect(screen.getByText(/didn't respond/)).toBeInTheDocument()
  })
})
