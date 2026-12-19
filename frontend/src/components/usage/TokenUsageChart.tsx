import React from 'react'
import {
  AreaChart,
  Area,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
  Legend,
} from 'recharts'
import { TelemetryMetricDataPoint, TelemetryMetricsResponse } from '@/hooks/useUsage'
import { EmptyState } from '@/components/shared/ui'
import { formatBucket } from '@/utils/format'
import { AXIS_STYLE, ChartFigure } from '@/components/shared/ChartFigure'

interface TokenUsageChartProps {
  data: TelemetryMetricsResponse | null
  seriesOf?: (point: TelemetryMetricDataPoint) => string
  /** What the values count, for the accessible description. */
  measure?: string
  /** One per series, in order of first appearance. */
  colors?: string[]
}

const COLORS = ['#3b82f6', '#10b981', '#f59e0b', '#ef4444', '#8b5cf6']

const bySource = (point: TelemetryMetricDataPoint) => point.source || 'unknown'

export const TokenUsageChart: React.FC<TokenUsageChartProps> = ({ data, seriesOf = bySource, measure = 'Tokens', colors = COLORS }) => {
  if (!data || data.data.length === 0) {
    return <EmptyState message="No token usage data available" />
  }

  const byTimestamp = new Map<string, Record<string, number>>()

  for (const point of data.data) {
    const ts = point.timestamp
    if (!byTimestamp.has(ts)) {
      byTimestamp.set(ts, {})
    }
    const record = byTimestamp.get(ts)!
    const series = seriesOf(point)
    record[series] = (record[series] || 0) + (point.sum ?? 0)
  }

  // Get all unique sources
  const sources = new Set<string>()
  for (const record of byTimestamp.values()) {
    for (const source of Object.keys(record)) {
      sources.add(source)
    }
  }

  // A series missing from a bucket is zero there; left undefined, the stacked areas break apart.
  const zeros = Object.fromEntries(Array.from(sources, source => [source, 0]))
  const chartData = Array.from(byTimestamp.entries())
    .map(([timestamp, values]) => ({
      timestamp,
      time: formatBucket(timestamp, data.granularity_minutes),
      ...zeros,
      ...values,
    }))
    .sort((a, b) => a.timestamp.localeCompare(b.timestamp))

  const sourceList = Array.from(sources)

  return (
    <ChartFigure label={`${measure} over time, stacked as areas by ${sourceList.join(', ')}.`}
      columns={['Time', ...sourceList]}
      rows={chartData.map(point => [point.time, ...sourceList.map(source => ((point as Record<string, unknown>)[source] as number | undefined ?? 0).toLocaleString())])}>
    <ResponsiveContainer width="100%" height={250}>
      <AreaChart data={chartData} margin={{ top: 10, right: 30, left: 0, bottom: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="#e2e8f0" />
        <XAxis
          dataKey="time"
          {...AXIS_STYLE}
        />
        <YAxis
          {...AXIS_STYLE}
          tickFormatter={(value) => formatNumber(value)}
        />
        <Tooltip
          formatter={(value: number, name: string) => [formatNumber(value), name]}
          labelFormatter={(label) => `Time: ${label}`}
          contentStyle={{
            backgroundColor: 'white',
            border: '1px solid #e2e8f0',
            borderRadius: '8px',
          }}
        />
        <Legend />
        {sourceList.map((source, i) => (
          <Area
            key={source}
            type="monotone"
            dataKey={source}
            stackId="1"
            stroke={colors[i % colors.length]}
            fill={colors[i % colors.length]}
            fillOpacity={0.6}
          />
        ))}
      </AreaChart>
    </ResponsiveContainer>
    </ChartFigure>
  )
}


function formatNumber(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)}K`
  return value.toString()
}
