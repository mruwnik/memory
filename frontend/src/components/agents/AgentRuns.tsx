import { useCallback, useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useAgents, type AgentRun, type RunStatus } from '@/hooks/useAgents'
import { formatRelativeTime } from '@/components/sources/shared'
import { runTitle, STATUS_LABELS, StatusBadge, TRIGGER_LABELS, workerStatus } from './StatusBadge'
import { Button, ButtonLink, EmptyState, ErrorState, List, LoadingState, Page, RefreshButton, Row, ToggleGroup, Toolbar } from '@/components/shared/ui'
import { formatCost } from '@/utils/format'

const LIMIT = 100 // also the page size: a full page means there may be older runs

const FILTERS: { value: RunStatus | 'all'; label: string }[] = [
  { value: 'all', label: 'All' },
  ...(['pending', 'running', 'done', 'failed', 'budget_exceeded', 'cancelled'] as const).map(s => ({ value: s, label: STATUS_LABELS[s] })),
]

export default function AgentRuns() {
  const { listRuns, listDefinitions } = useAgents()
  // In the URL, so coming back from a run keeps the filter.
  const [params, setParams] = useSearchParams()
  const status = FILTERS.find(f => f.value === params.get('status'))?.value ?? 'all'
  const setStatus = (next: RunStatus | 'all') => setParams(next === 'all' ? {} : { status: next }, { replace: true })
  const [runs, setRuns] = useState<AgentRun[] | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  // null until loaded, so a missing name then means the agent was deleted.
  const [agentNames, setAgentNames] = useState<Map<number, string> | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [more, setMore] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const filter = status === 'all' ? undefined : status

  // Bumped by every page-1 load, so a "Load more" that outlives its filter or a refresh is dropped.
  const generation = useRef(0)
  const [moreError, setMoreError] = useState<string | null>(null)

  const load = useCallback(() => {
    const mine = ++generation.current
    setError(null)
    setMoreError(null)
    setLoadingMore(false)
    setRefreshing(true)
    listRuns({ status: filter, limit: LIMIT })
      .then(page => {
        if (mine !== generation.current) return
        setRuns(page)
        setMore(page.length === LIMIT)
      })
      .catch(e => { if (mine === generation.current) setError(e.message) })
      .finally(() => { if (mine === generation.current) setRefreshing(false) })
  }, [listRuns, filter])

  const loadMore = () => {
    const last = runs?.[runs.length - 1]
    if (!last?.created_at) return
    const mine = generation.current
    setLoadingMore(true)
    setMoreError(null)
    listRuns({ status: filter, limit: LIMIT, before: { createdAt: last.created_at, id: last.id } })
      .then(page => {
        if (mine !== generation.current) return
        setRuns(held => [...(held ?? []), ...page])
        setMore(page.length === LIMIT)
        setLoadingMore(false)
      })
      .catch(e => {
        if (mine !== generation.current) return
        setMoreError(e.message)
        setLoadingMore(false)
      })
  }

  useEffect(() => {
    setRuns(null)
    load()
  }, [load])

  // Names are a nicety: without them a run is titled by its id.
  useEffect(() => {
    listDefinitions().then(defs => setAgentNames(new Map(defs.map(d => [d.id, d.name])))).catch(() => {})
  }, [listDefinitions])

  return (
    <Page
      back={{ to: '/agents', label: 'Agents' }}
      title="Agent runs"
      actions={<ButtonLink to="/agents/runs/new" variant="primary">New ad-hoc run</ButtonLink>}
    >
      <Toolbar actions={<RefreshButton onClick={load} loading={refreshing} />}>
        <ToggleGroup label="Filter by status" options={FILTERS} value={status} onChange={setStatus} />
      </Toolbar>
      {error && <ErrorState message={error} onRetry={load} />}
      {runs === null && !error && <LoadingState message="Loading runs..." />}
      {runs?.length === 0 && <EmptyState message="No runs" />}
      {!!runs?.length && (
        <List aria-busy={refreshing}>
          {runs.map(r => (
            <Row
              key={r.id}
              to={`/agents/runs/${r.id}`}
              title={<>{r.starred && <span aria-label="Starred">★ </span>}{runTitle(r, r.definition_id === null || agentNames === null ? null : agentNames.get(r.definition_id) ?? `Deleted agent (#${r.definition_id})`)}</>}
              badges={<StatusBadge status={r.status} />}
              meta={[
                r.model && <span className="font-mono">{r.model}</span>,
                formatRelativeTime(r.created_at),
                r.executor === 'workers' ? workerStatus(r) ?? 'Run by a worker' : formatCost(r.cost_usd),
                TRIGGER_LABELS[r.trigger_kind] ?? r.trigger_kind,
              ]}
            >
              <p className="text-slate-600 line-clamp-2 whitespace-pre-line break-words">{r.input}</p>
            </Row>
          ))}
        </List>
      )}
      {moreError && <p role="alert" className="text-red-700">Couldn't load older runs: {moreError}</p>}
      {more && <Button onClick={loadMore} disabled={loadingMore}>{loadingMore ? 'Loading...' : moreError ? 'Retry' : 'Load more'}</Button>}
    </Page>
  )
}
