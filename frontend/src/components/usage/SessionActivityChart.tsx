import React from 'react'
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
} from 'recharts'
import { TelemetryMetricsResponse } from '@/hooks/useUsage'
import { EmptyState } from '@/components/shared/ui'
import { formatBucket } from '@/utils/format'
import { AXIS_STYLE, ChartFigure } from '@/components/shared/ChartFigure'

interface SessionActivityChartProps {
  data: TelemetryMetricsResponse | null
}

export const SessionActivityChart: React.FC<SessionActivityChartProps> = ({ data }) => {
  if (!data || data.data.length === 0) {
    return <EmptyState message="No session data available" />
  }

  const chartData = data.data
    .sort((a, b) => a.timestamp.localeCompare(b.timestamp))
    .map(point => ({
      timestamp: point.timestamp,
      time: formatBucket(point.timestamp, data.granularity_minutes),
      sessions: point.count,
    }))

  return (
    <ChartFigure label="Sessions over time, as bars." columns={['Time', 'Sessions']}
      rows={chartData.map(point => [point.time, point.sessions])}>
    <ResponsiveContainer width="100%" height={250}>
      <BarChart data={chartData} margin={{ top: 10, right: 30, left: 0, bottom: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="#e2e8f0" />
        <XAxis
          dataKey="time"
          {...AXIS_STYLE}
        />
        <YAxis
          {...AXIS_STYLE}
          allowDecimals={false}
        />
        <Tooltip
          formatter={(value: number) => [value, 'Sessions']}
          labelFormatter={(label) => `Time: ${label}`}
          contentStyle={{
            backgroundColor: 'white',
            border: '1px solid #e2e8f0',
            borderRadius: '8px',
          }}
        />
        <Bar
          dataKey="sessions"
          fill="#8b5cf6"
          radius={[4, 4, 0, 0]}
        />
      </BarChart>
    </ResponsiveContainer>
    </ChartFigure>
  )
}
