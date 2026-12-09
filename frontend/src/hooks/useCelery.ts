import { useCallback } from 'react'
import { useAuth } from './useAuth'
import { apiJson } from './apiError'

export interface BeatScheduleEntry {
  key: string
  name: string
  task: string
  schedule_display: string
  last_run: string | null
  last_status: string | null
  last_duration_ms: number | null
}

export interface TaskActivityEntry {
  task: string
  total: number
  success: number
  failure: number
  avg_duration_ms: number | null
}

export interface TaskTotals {
  total: number
  success: number
  failure: number
  avg_duration_ms: number | null
}

export interface TaskFailure {
  task: string
  timestamp: string | null
  duration_ms: number | null
  labels: Record<string, unknown>
  error: string | null
}

export interface TaskActivity {
  hours: number
  by_task: TaskActivityEntry[]
  totals: TaskTotals
  recent_failures: TaskFailure[]
}

export const useCelery = () => {
  const { apiCall } = useAuth()

  const getBeatSchedule = useCallback(() => apiJson<BeatScheduleEntry[]>(apiCall, '/api/celery/beat-schedule', 'Failed to fetch beat schedule'), [apiCall])

  const getTaskActivity = useCallback((hours: number = 24) => apiJson<TaskActivity>(apiCall, `/api/celery/task-activity?hours=${hours}`, 'Failed to fetch task activity'), [apiCall])

  return { getBeatSchedule, getTaskActivity }
}
