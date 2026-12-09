import { useEffect, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { TERMINAL_STATUSES, useAgents, type AgentRun, type Block, type RunStep } from '@/hooks/useAgents'
import { runTitle, STATUS_LABELS, StatusBadge, TRIGGER_LABELS, workerStatus } from './StatusBadge'
import { Badge, Button, ButtonLink, ConfirmButton, DetailList, Disclosure, List, Notice, Page, Row, Section, useActionNotice, type Tone } from '@/components/shared/ui'
import { isForbiddenOrMissing } from '@/hooks/useMCP'
import { formatCost } from '@/utils/format'
import { formatUserDateTime } from '@/utils/timezones'

const POLL_MS = 2000
const PAGE_SIZE = 100
const MAX_RETRY_MS = 30_000
const LONG_INPUT = 200
// agent_wait reports a run you can't see as unknown, with no status code; access denials and HTTP 403/404 arrive typed.
const UNKNOWN_RUN = /unknown run/i

const formatDuration = (start: string, end: string) => {
  const seconds = Math.round((Date.parse(end) - Date.parse(start)) / 1000)
  const [h, m, s] = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
  return h ? `${h}h ${m}m` : m ? `${m}m ${s}s` : `${s}s`
}

// Model and tool output is untrusted: it is only ever rendered as plain text.
function BlockView({ block }: { block: Block }) {
  switch (block.type) {
    case 'text':
      return <div className="whitespace-pre-wrap">{block.text}</div>
    case 'reasoning':
      return (
        <details className="text-slate-600 text-sm">
          <summary>reasoning</summary>
          <div className="whitespace-pre-wrap">{block.text}</div>
        </details>
      )
    case 'tool_call':
      return (
        <div className="text-sm">
          <span className="font-mono text-primary-dark">{block.name}</span>
          {block.executed_by === 'provider' && <span className="ml-2 text-xs text-slate-600">(run by provider)</span>}
          <pre className="bg-slate-50 p-2 rounded text-xs overflow-x-auto">{JSON.stringify(block.input, null, 2)}</pre>
        </div>
      )
    case 'tool_result':
      return (
        <details className={`text-sm ${block.is_error ? 'text-red-700' : ''}`} open={block.text.length < 500}>
          <summary className="font-mono">
            {block.name} → {block.is_error ? 'error' : 'result'}{block.duration_ms != null ? ` (${block.duration_ms} ms)` : ''}
          </summary>
          <pre className="bg-slate-50 p-2 rounded text-xs whitespace-pre-wrap">{block.text}</pre>
        </details>
      )
  }
}

const contextTokens = (usage: Record<string, number>) =>
  (usage.input_tokens ?? 0) + (usage.cache_read_tokens ?? 0) + (usage.cache_write_tokens ?? 0)

const KIND_TONES: Record<RunStep['kind'], Tone> = {
  user: 'neutral',
  assistant: 'primary',
  tool_results: 'info',
  notice: 'warning',
}

/** Steps not already held: overlapping polls can return the same page twice. */
const appendNew = (held: RunStep[], fresh: RunStep[]) => {
  const last = held.length ? held[held.length - 1].seq : -1
  return [...held, ...fresh.filter(s => s.seq > last)]
}

export default function RunViewPage() {
  const { runId = '' } = useParams()
  // A new run id starts from a clean view rather than appending to the old one.
  return <RunView key={runId} runId={runId} />
}

function RunView({ runId }: { runId: string }) {
  const { waitRun, cancelRun, starRun, getDefinition } = useAgents()
  // Agent pages link here with ?from=agent, so Back returns to the agent rather than all runs.
  const fromAgent = useSearchParams()[0].get('from') === 'agent'
  const [run, setRun] = useState<AgentRun | null>(null)
  const [steps, setSteps] = useState<RunStep[]>([])
  const [error, setError] = useState<string | null>(null)
  const [attempt, setAttempt] = useState(0)
  const [agentName, setAgentName] = useState<string | null>(null)
  const { run: act, notice } = useActionNotice()
  // Only a run seen live announces its end; opening a finished run has nothing to announce.
  const sawLive = useRef(false)

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    let stopped = false
    let lastSeq = -1
    let failures = 0
    const tick = async () => {
      let delay = POLL_MS
      try {
        const { run: latest, steps: fresh } = await waitRun(runId, lastSeq, 0, PAGE_SIZE)
        if (stopped) return
        if (fresh.length) lastSeq = Math.max(lastSeq, fresh[fresh.length - 1].seq)
        setSteps(held => appendNew(held, fresh))
        setRun(latest)
        setError(null)
        failures = 0
        if (fresh.length === PAGE_SIZE) delay = 0
        else if (TERMINAL_STATUSES.includes(latest.status)) return
      } catch (e) {
        if (stopped) return
        const message = (e as Error).message
        setError(message)
        // A missing or forbidden run won't appear by waiting; anything else may be transient, so back off and retry.
        if (isForbiddenOrMissing(e) || UNKNOWN_RUN.test(message)) return
        failures += 1
        delay = Math.min(POLL_MS * 2 ** failures, MAX_RETRY_MS)
      }
      if (!stopped) timer = setTimeout(tick, delay)
    }
    tick()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [runId, waitRun, attempt])

  const definitionId = run?.definition_id ?? null
  useEffect(() => {
    if (definitionId === null) return
    // The name is a nicety: without it the run is titled by the agent's id.
    getDefinition(definitionId).then(d => setAgentName(d.name)).catch(() => {})
  }, [definitionId, getDefinition])

  const retry = () => setAttempt(n => n + 1)
  const runs = { to: '/agents/runs', label: 'Runs' }
  if (!run) return <Page back={runs} title="Run" loading="Loading run..." error={error} onRetry={retry} />
  const live = !TERMINAL_STATUSES.includes(run.status)
  if (live) sawLive.current = true
  const agent = run.definition_id === null ? null : runTitle(run, agentName)
  // A worker runs on its own credentials and model, so the server records no cost, turns or tokens for it.
  const byWorker = run.executor === 'workers'
  const reported = run.worker_usage
  const model = run.model ?? reported?.model
  const back = agent && fromAgent ? { to: `/agents/${run.definition_id}`, label: agent } : runs

  return (
    <Page
      back={back}
      title={<>{runTitle(run, agentName)} <StatusBadge status={run.status} /></>}
      documentTitle={runTitle(run, agentName)}
      actions={<>
        {run.definition_id === null && !run.agent && !run.queue && run.spec && (
          <ButtonLink to={`/agents/runs/new?from=${run.id}`}>Edit and run again</ButtonLink>
        )}
        <Button aria-pressed={run.starred} title="Starred runs are kept past retention" onClick={() => act(async () => setRun(await starRun(run.id, !run.starred)))}>
          <span aria-hidden="true">{run.starred ? '★' : '☆'}</span> Star
        </Button>
        {live && (
          <ConfirmButton size="md" confirm="Cancel this run? It stops now and can't be resumed." confirmLabel="Cancel run" cancelLabel="Keep running"
            onConfirm={() => act(async () => setRun(await cancelRun(run.id)))}>Cancel run</ConfirmButton>
        )}
      </>}
    >
    <DetailList items={[
      ['Agent', agent && <Link to={`/agents/${run.definition_id}`} className="text-primary hover:underline">{agent}</Link>],
      ['Input', run.input.length > LONG_INPUT || run.input.includes('\n')
        ? <Disclosure summary="Show input"><div className="whitespace-pre-wrap">{run.input}</div></Disclosure>
        : run.input],
      ['Model', model ? <span className="font-mono">{model}</span> : byWorker && 'Chosen by the worker'],
      ['Trigger', TRIGGER_LABELS[run.trigger_kind] ?? run.trigger_kind],
      ['Worker', run.worker_label],
      ['Started by', run.parent_run_id && <Link to={`/agents/runs/${run.parent_run_id}`} className="text-primary hover:underline">Parent run</Link>],
      ['Started', run.started_at && formatUserDateTime(run.started_at)],
      ['Duration', run.started_at && run.finished_at && formatDuration(run.started_at, run.finished_at)],
      ['Cost', byWorker
        ? `Paid by the worker${reported?.cost_usd != null ? ` (reports ${formatCost(reported.cost_usd)})` : ''}`
        : `${formatCost(run.cost_usd)} of ${formatCost(run.max_cost_usd)}`],
      ['Turns', !byWorker && run.num_turns],
      ['Tokens', byWorker
        ? reported && (reported.input_tokens != null || reported.output_tokens != null)
          && `${(reported.input_tokens ?? 0).toLocaleString()} in / ${(reported.output_tokens ?? 0).toLocaleString()} out, as the worker reports`
        : `${contextTokens(run.usage).toLocaleString()} context (${(run.usage.cache_read_tokens ?? 0).toLocaleString()} cached) / ${(run.usage.output_tokens ?? 0).toLocaleString()} out`],
    ]} />
    {notice}
    {error && <Notice tone="error" onRetry={retry}>{error}</Notice>}
    {run.error && <Notice tone="error">{run.error}</Notice>}
    {run.result && (
      <Notice tone={run.status === 'done' ? 'success' : 'warning'}>
        {typeof run.result.text === 'string' ? run.result.text : JSON.stringify(run.result, null, 2)}
      </Notice>
    )}
    <Section title="Transcript">
      {steps.length === 0 && <p className="text-sm text-slate-500">{live ? 'No steps yet.' : 'This run recorded no steps.'}</p>}
      {steps.length > 0 && (
        <List>
          {steps.map(step => (
            <Row key={step.seq} title={`#${step.seq}`} badges={<Badge tone={KIND_TONES[step.kind]}>{step.kind}</Badge>}
              meta={[step.cost_usd && formatCost(step.cost_usd)]}>
              {step.content.map((block, i) => <BlockView key={i} block={block} />)}
            </Row>
          ))}
        </List>
      )}
    </Section>
    <div role="status" className="text-sm text-slate-600">
      {live ? workerStatus(run) ?? 'running…' : sawLive.current && `Run finished: ${STATUS_LABELS[run.status]}`}
    </div>
  </Page>
)
}
