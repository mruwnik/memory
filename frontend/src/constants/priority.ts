// Priority and due-date presentation shared by task views
import type { Tone } from '@/components/shared/ui'

export const PRIORITY_ORDER: Record<string, number> = {
  urgent: 0,
  high: 1,
  medium: 2,
  low: 3,
}

export const PRIORITY_TONES: Record<string, Tone> = {
  urgent: 'danger',
  high: 'warning',
  medium: 'info',
  low: 'neutral',
}

/** When a task is due, as a local Date. A due date set without a time is stored
 * as midnight UTC, and means that calendar day in every timezone. */
export const dueAt = (dueDate: string): Date => {
  const date = new Date(dueDate)
  const midnightUtc =
    date.getUTCHours() === 0 && date.getUTCMinutes() === 0 && date.getUTCSeconds() === 0 && date.getUTCMilliseconds() === 0
  return midnightUtc ? new Date(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate()) : date
}

/** "Overdue", "Today", "Tomorrow" or a short date, with the tone to show it in. */
export const dueLabel = (dueDate: string, now = new Date()): { text: string; tone: Tone } => {
  const day = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  const date = dueAt(dueDate)
  const days = Math.round((day(date) - day(now)) / 86400000)
  if (days < 0) return { text: 'Overdue', tone: 'danger' }
  if (days === 0) return { text: 'Today', tone: 'warning' }
  if (days === 1) return { text: 'Tomorrow', tone: 'info' }
  return { text: date.toLocaleDateString('en-US', { month: 'short', day: 'numeric' }), tone: 'neutral' }
}
