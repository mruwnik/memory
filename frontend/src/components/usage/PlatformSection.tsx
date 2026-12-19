import { useCallback, useEffect, useState } from 'react'
import {
  PlatformStats,
  PlatformUsageResponse,
  TelemetryMetricsResponse,
  TelemetryRawResponse,
  useUsage,
} from '@/hooks/useUsage'
import { useNewestRequest } from '@/hooks/useNewestRequest'
import { Card, CardGrid, EmptyState, LoadingState, Notice, Section, Stat, StatGrid, Table, ToggleGroup } from '@/components/shared/ui'
import { formatCost } from '@/utils/format'
import { TokenUsageChart } from './TokenUsageChart'
import { RecentEventsTable } from './RecentEventsTable'
import { formatTokens } from './UsageChart'

type TokenSplit = 'model' | 'type'

const TOKEN_SPLITS: { value: TokenSplit; label: string }[] = [
  { value: 'model', label: 'By model' },
  { value: 'type', label: 'By type' },
]
const TOKEN_TYPES = [
  ['input_tokens', 'Input'],
  ['output_tokens', 'Output'],
  ['cache_read_tokens', 'Cache read'],
  ['cache_write_tokens', 'Cache write'],
] as const
const OUTCOME_COLORS = ['#10b981', '#ef4444']
const TEST_SPAN = 'anthropic.test'

interface PlatformSectionProps {
  hours: number
  granularity: number
  userId?: number
  apiKeyId?: number
  /** False until the user filter is known. */
  ready: boolean
  /** Changing it reloads. */
  refreshes: number
}

/** Claude Platform (API) usage from the spans a Claude Console telemetry destination sends. */
export const PlatformSection = ({ hours, granularity, userId, apiKeyId, ready, refreshes }: PlatformSectionProps) => {
  const { getPlatformUsage, getRawEvents } = useUsage()
  const [usage, setUsage] = useState<PlatformUsageResponse | null>(null)
  const [spans, setSpans] = useState<TelemetryRawResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [split, setSplit] = useState<TokenSplit>('model')

  const begin = useNewestRequest()
  const load = useCallback(async () => {
    if (!ready) return
    const isStale = begin()
    setError(null)
    const to = new Date()
    const from = new Date(to.getTime() - hours * 3600_000)
    try {
      const [usageRes, spansRes] = await Promise.all([
        getPlatformUsage({ from, to, granularity, userId, apiKeyId }),
        getRawEvents({ from, to, userId, apiKeyId, eventType: ['span'], excludeName: [TEST_SPAN], limit: 20 }),
      ])
      if (isStale()) return
      setUsage(usageRes)
      setSpans(spansRes)
    } catch (err) {
      if (isStale()) return
      setUsage(null)
      setError(err instanceof Error ? err.message : 'Failed to load Claude Platform usage')
    }
  }, [getPlatformUsage, getRawEvents, hours, granularity, userId, apiKeyId, ready, begin])

  useEffect(() => { load() }, [load, refreshes])

  const hasData = usage && (usage.series.length > 0 || usage.tools.length > 0)

  return (
    <Section
      title="Claude Platform"
      region
      description="Requests, tokens and latency from the traces a Claude Console telemetry destination sends to this server."
    >
      {error && <Notice tone="error" onRetry={load}>{error}</Notice>}
      {!usage && !error && <LoadingState message="Loading Claude Platform traces..." />}
      {usage && !hasData && <EmptyState message={emptyMessage(usage, spans)} />}
      {usage && hasData && <PlatformPanels usage={usage} spans={spans} split={split} onSplit={setSplit} />}
    </Section>
  )
}

const emptyMessage = (usage: PlatformUsageResponse, spans: TelemetryRawResponse | null): string => {
  if (spans?.total) return 'Spans arrived in this period, but none were API requests, model requests or tool calls.'
  if (usage.test_spans) return "Only the telemetry destination's test spans arrived in this period."
  return 'No Claude Platform traces in this period. A Claude Console telemetry destination reports here when it points at this server\'s /telemetry endpoint.'
}

const PlatformPanels = ({ usage, spans, split, onSplit }: {
  usage: PlatformUsageResponse
  spans: TelemetryRawResponse | null
  split: TokenSplit
  onSplit: (split: TokenSplit) => void
}) => {
  const { totals } = usage
  const tokenPoints = usage.series.flatMap(p =>
    split === 'model'
      ? [{ timestamp: p.timestamp, series: p.model ?? 'Unknown model', value: p.tokens }]
      : TOKEN_TYPES.map(([key, label]) => ({ timestamp: p.timestamp, series: label, value: p[key] })),
  )
  const outcomePoints = usage.series.flatMap(p => [
    { timestamp: p.timestamp, series: 'Succeeded', value: p.requests - p.errors },
    { timestamp: p.timestamp, series: 'Failed', value: p.errors },
  ])

  return (
    <>
      <StatGrid>
        <Stat label="Requests" value={totals.requests.toLocaleString()}
          hint={totals.requests ? `${Math.round((100 * totals.errors) / totals.requests)}% failed` : 'Messages API'} />
        <Stat label="Tokens" value={formatTokens(totals.tokens)} hint="Input, output and cache" />
        <Stat label="Estimated cost" value={totals.estimated_cost_usd === null ? '—' : formatCost(totals.estimated_cost_usd)}
          hint={totals.unpriced_tokens
            ? `Excludes ${formatTokens(totals.unpriced_tokens)} unpriced tokens`
            : "From memory's model prices, not billing"} />
        <Stat label="Latency (p50)" value={formatMs(totals.p50_ms)} hint={`p95 ${formatMs(totals.p95_ms)}`} />
        <Stat label="Time to first token (p50)" value={formatMs(totals.ttft_p50_ms)}
          hint={`p95 ${formatMs(totals.ttft_p95_ms)} · streaming only`} />
      </StatGrid>
      <CardGrid>
        <Card title="Tokens over time" className="lg:col-span-2"
          actions={<ToggleGroup label="Split tokens" options={TOKEN_SPLITS} value={split} onChange={onSplit} />}>
          <TokenUsageChart data={asMetrics(usage, tokenPoints)} />
        </Card>
        <Card title="Requests" description="Messages API requests by outcome.">
          <TokenUsageChart data={asMetrics(usage, outcomePoints)} measure="Requests" colors={OUTCOME_COLORS} />
        </Card>
        <Card title="Tools" description="Tools the API and Managed Agents ran.">
          {usage.tools.length === 0 ? <EmptyState message="No tool calls" /> : (
            <Table>
              <thead>
                <tr><th>Tool</th><th className="text-right">Calls</th><th className="text-right">Failed</th><th className="text-right">p50</th><th className="text-right">p95</th></tr>
              </thead>
              <tbody>
                {usage.tools.map(t => (
                  <tr key={t.name}>
                    <td className="font-mono text-xs">{t.name}</td>
                    <td className="text-right tabular-nums">{t.calls.toLocaleString()}</td>
                    <td className="text-right tabular-nums">{t.errors.toLocaleString()}</td>
                    <td className="text-right tabular-nums">{formatMs(t.p50_ms)}</td>
                    <td className="text-right tabular-nums">{formatMs(t.p95_ms)}</td>
                  </tr>
                ))}
              </tbody>
            </Table>
          )}
        </Card>
        <Card title="By model" className="lg:col-span-2">
          <StatsTable label="Model" rows={usage.models} />
        </Card>
        <Card title="By workspace" className="lg:col-span-2">
          <StatsTable label="Workspace" rows={usage.workspaces} />
        </Card>
        <Card title="Recent spans" className="lg:col-span-2">
          <RecentEventsTable events={spans?.events ?? []} />
        </Card>
      </CardGrid>
    </>
  )
}

const StatsTable = ({ label, rows }: { label: string; rows: PlatformStats[] }) => (
  <Table>
    <thead>
      <tr>
        <th>{label}</th>
        <th className="text-right">Requests</th>
        <th className="text-right">Failed</th>
        <th className="text-right">Tokens</th>
        <th className="text-right">Est. cost</th>
        <th className="text-right">p50</th>
        <th className="text-right">p95</th>
      </tr>
    </thead>
    <tbody>
      {rows.map(r => (
        <tr key={r.name ?? ''}>
          <td className="font-mono text-xs">{r.name ?? 'Unknown'}</td>
          <td className="text-right tabular-nums">{r.requests.toLocaleString()}</td>
          <td className="text-right tabular-nums">{r.errors.toLocaleString()}</td>
          <td className="text-right tabular-nums">{formatTokens(r.tokens)}</td>
          <td className="text-right tabular-nums"
            title={r.unpriced_tokens ? `Excludes ${formatTokens(r.unpriced_tokens)} unpriced tokens` : undefined}>
            {r.estimated_cost_usd === null ? '—' : formatCost(r.estimated_cost_usd)}
          </td>
          <td className="text-right tabular-nums">{formatMs(r.p50_ms)}</td>
          <td className="text-right tabular-nums">{formatMs(r.p95_ms)}</td>
        </tr>
      ))}
    </tbody>
  </Table>
)

/** TokenUsageChart reads metric points; each point's series goes in `source`. */
const asMetrics = (
  usage: PlatformUsageResponse,
  points: { timestamp: string; series: string; value: number }[],
): TelemetryMetricsResponse => ({
  metric: '',
  granularity_minutes: usage.granularity_minutes,
  from: usage.from_time,
  to: usage.to_time,
  group_by: ['source'],
  data: points.map(p => ({ timestamp: p.timestamp, count: 1, sum: p.value, min: null, max: null, source: p.series })),
})

const formatMs = (ms: number | null): string => {
  if (ms === null) return '—'
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`
}
