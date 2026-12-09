import { describe, it, expect, vi, beforeEach } from 'vitest'
import { Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { renderWithRouter, screen, waitFor, within } from '@/test/utils'
import { MCPError } from '@/hooks/useMCP'
import { defaultSpec, type Catalog } from '@/hooks/useAgents'
import AgentEditor from './AgentEditor'

const catalog: Catalog = {
  builtins: [],
  tools: [],
  models: [{
    model: 'anthropic/claude-sonnet-5-5',
    capabilities: { tool_choice_required: false, strict_tools: true, reasoning_levels: ['medium'], sampling_params: false, native_web_search: true, native_web_fetch: true, max_output_tokens: 128000 },
    extras_schema: {},
  }],
  ceilings: { max_timeout_sec: 1800, max_runs_per_hour: 60, default_user_key_run_cost_usd: '2.00', default_user_key_daily_cost_usd: '20.00' },
  default_model: 'anthropic/claude-sonnet-5-5',
  agents: [],
  subscription_source_types: [],
  mcp_servers: [],
  provider_keys: [],
}

const saveDefinition = vi.fn()
const agents = {
  catalog: async () => catalog,
  saveDefinition,
  getDefinition: vi.fn(),
  deleteDefinition: vi.fn(),
  startRun: vi.fn(),
  listRuns: vi.fn(),
  listDefinitions: vi.fn().mockResolvedValue([]),
  listSubscriptions: vi.fn().mockResolvedValue({ subscriptions: [], timers: [] }),
}

vi.mock('@/hooks/useAgents', async (orig) => ({
  ...(await orig<typeof import('@/hooks/useAgents')>()),
  useAgents: () => agents,
}))

beforeEach(() => { saveDefinition.mockReset() })

const Where = () => <p data-testid="where">{useLocation().pathname}</p>
const Back = () => {
  const navigate = useNavigate()
  return <button onClick={() => navigate(-1)}>Back</button>
}

const renderAt = (path: string) => renderWithRouter(
  <><Routes><Route path="/agents/:id" element={<AgentEditor />} /><Route path="/agents" element={<p>Agent list</p>} /></Routes><Where /><Back /></>,
  { initialEntries: [path] },
)

describe('AgentEditor', () => {
  it('enables Create only once the agent has a name', async () => {
    const { user } = renderAt('/agents/new')
    const create = await screen.findByRole('button', { name: 'Create agent' })
    expect(create).toBeDisabled()
    await user.type(screen.getByLabelText('Name'), 'digest')
    expect(create).toBeEnabled()
  })

  it('shows a save failure next to the button that caused it', async () => {
    saveDefinition.mockRejectedValue(new Error('max_runs_per_hour too high'))
    const { user } = renderAt('/agents/new')
    await user.type(await screen.findByLabelText('Name'), 'digest')
    await user.click(screen.getByRole('button', { name: 'Create agent' }))
    const create = await screen.findByRole('button', { name: 'Create agent' })
    expect(create.parentElement).toHaveTextContent('max_runs_per_hour too high')
  })

  it.each([
    ['a non-numeric id', '/agents/abc', new Error('unused')],
    ['an unknown id', '/agents/99999', new Error('unknown agent definition 99999')],
    ["someone else's agent", '/agents/5', new MCPError('No permission', undefined, true)],
    ['an HTTP 404', '/agents/6', new MCPError('MCP call agent_fetch failed (404) Not Found', 404)],
  ])('explains %s, with no retry', async (_, path, error) => {
    agents.getDefinition.mockRejectedValue(error)
    agents.listRuns.mockResolvedValue([])
    renderAt(path)
    expect(await screen.findByRole('alert')).toHaveTextContent("This agent doesn't exist or isn't yours")
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Agents/ })).toHaveAttribute('href', '/agents')
  })

  it('starts blank when Back returns from a just-created agent to New agent', async () => {
    const created = { id: 7, name: 'digest', description: 'daily', spec: defaultSpec('anthropic/claude-sonnet-5-5'), may_start: [] }
    saveDefinition.mockResolvedValue(created)
    agents.getDefinition.mockResolvedValue(created)
    agents.listRuns.mockResolvedValue([])
    const { user } = renderAt('/agents/new')
    await user.type(await screen.findByLabelText('Name'), 'digest')
    await user.click(screen.getByRole('button', { name: 'Create agent' }))
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/agents/7'))

    await user.click(screen.getByRole('button', { name: 'Back' }))

    expect(await screen.findByRole('button', { name: 'Create agent' })).toBeInTheDocument()
    expect(screen.getByLabelText('Name')).toHaveValue('')
    expect(screen.getByLabelText('Description')).toHaveValue('')
  })

  it('does not ask to discard when saving a new agent takes you to its page', async () => {
    saveDefinition.mockResolvedValue({ id: 7, name: 'digest', description: '', spec: defaultSpec('anthropic/claude-sonnet-5-5'), may_start: [] })
    agents.getDefinition.mockResolvedValue({ id: 7, name: 'digest', description: '', spec: defaultSpec('anthropic/claude-sonnet-5-5'), may_start: [] })
    agents.listRuns.mockResolvedValue([])
    const { user } = renderAt('/agents/new')
    await user.type(await screen.findByLabelText('Name'), 'digest')
    await user.click(screen.getByRole('button', { name: 'Create agent' }))
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/agents/7'))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('does not ask to discard when deleting an agent with unsaved edits', async () => {
    const stored = { id: 7, name: 'digest', description: '', spec: defaultSpec('anthropic/claude-sonnet-5-5'), may_start: [] }
    agents.getDefinition.mockResolvedValue(stored)
    agents.listRuns.mockResolvedValue([])
    agents.deleteDefinition.mockResolvedValue(undefined)
    const { user } = renderAt('/agents/7')
    await user.type(await screen.findByLabelText('Name'), '!')
    await user.click(screen.getByRole('button', { name: 'Delete agent' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete agent' }))
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/agents'))
    expect(screen.getByText('Agent list')).toBeInTheDocument()
    expect(screen.queryByText(/Discard unsaved changes/)).not.toBeInTheDocument()
  })

  it('shows the warnings a save returns, until the next save', async () => {
    const stored = { id: 7, name: 'digest', description: '', spec: defaultSpec('anthropic/claude-sonnet-5-5'), may_start: [] }
    const warning = 'An ingest subscription feeds this agent: outside content can now steer web_fetch'
    agents.getDefinition.mockResolvedValue(stored)
    agents.listRuns.mockResolvedValue([])
    saveDefinition.mockResolvedValueOnce({ ...stored, name: 'digest!', warnings: [warning] })
    saveDefinition.mockResolvedValueOnce({ ...stored, name: 'digest!!' })
    const { user } = renderAt('/agents/7')
    await user.type(await screen.findByLabelText('Name'), '!')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByText(warning)).toBeInTheDocument()

    await user.type(screen.getByLabelText('Name'), '!')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.queryByText(warning)).not.toBeInTheDocument())
  })

  it('saves the worker-only agents it may start, offering only those', async () => {
    const spec = defaultSpec('anthropic/claude-sonnet-5-5')
    const stored = { id: 7, name: 'triage', description: '', spec, may_start: [] }
    agents.getDefinition.mockResolvedValue(stored)
    agents.listRuns.mockResolvedValue([])
    agents.listDefinitions.mockResolvedValue([
      stored,
      { id: 8, name: 'coder', description: '', spec: { ...spec, placement: 'runner_only' }, may_start: [] },
      { id: 9, name: 'digest', description: '', spec, may_start: [] },
    ])
    saveDefinition.mockResolvedValue({ ...stored, may_start: [8] })
    const { user } = renderAt('/agents/7')
    await user.click(await screen.findByLabelText('May start on workers'))
    expect(within(screen.getByRole('listbox')).getAllByRole('option').map(o => o.textContent)).toEqual(['coder'])

    await user.click(screen.getByRole('option', { name: 'coder' }))
    await user.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(saveDefinition).toHaveBeenCalledWith(expect.objectContaining({ mayStart: [8] })))
  })

  it('asks before leaving a dirty agent', async () => {
    agents.getDefinition.mockResolvedValue({ id: 7, name: 'digest', description: '', spec: defaultSpec('anthropic/claude-sonnet-5-5'), may_start: [] })
    agents.listRuns.mockResolvedValue([])
    const { user } = renderAt('/agents/7')
    await user.type(await screen.findByLabelText('Name'), '!')
    await user.click(screen.getByRole('link', { name: /Agents/ }))
    expect(screen.getByText(/Discard unsaved changes/)).toBeInTheDocument()
    expect(screen.queryByText('Agent list')).not.toBeInTheDocument()
  })
})
