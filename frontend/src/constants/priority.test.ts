import { beforeEach, describe, it, expect, vi } from 'vitest'
import {
  PRIORITY_ORDER,
  dueLabel,
} from './priority'

describe('PRIORITY_ORDER', () => {
  it('orders priorities from urgent (0) to low (3)', () => {
    expect(PRIORITY_ORDER).toEqual({ urgent: 0, high: 1, medium: 2, low: 3 })
  })

  it.each([
    ['urgent', 'high'],
    ['high', 'medium'],
    ['medium', 'low'],
  ])('ranks %s above %s', (higher, lower) => {
    expect(PRIORITY_ORDER[higher]).toBeLessThan(PRIORITY_ORDER[lower])
  })
})

describe('dueLabel', () => {
  const now = new Date(2030, 5, 15, 12)
  it.each([
    [new Date(2030, 5, 14, 23).toISOString(), 'Overdue', 'danger'],
    [new Date(2030, 5, 15, 1).toISOString(), 'Today', 'warning'],
    [new Date(2030, 5, 16, 22).toISOString(), 'Tomorrow', 'info'],
    [new Date(2030, 5, 20, 9).toISOString(), 'Jun 20', 'neutral'],
  ])('labels %s as %s', (due, text, tone) => {
    expect(dueLabel(due, now)).toEqual({ text, tone })
  })
})

describe('dueLabel west of UTC', () => {
  beforeEach(() => {
    vi.stubEnv('TZ', 'America/New_York')
  })

  // A due date picked as a date is stored as midnight UTC: it is that day everywhere.
  it.each([
    ['2026-12-10T00:00:00+00:00', [2026, 11, 9, 20], 'Tomorrow', 'info'],
    ['2026-12-10T00:00:00+00:00', [2026, 11, 10, 20], 'Today', 'warning'],
    ['2026-12-10T00:00:00Z', [2026, 11, 11, 9], 'Overdue', 'danger'],
    ['2026-12-20T00:00:00+00:00', [2026, 11, 10, 9], 'Dec 20', 'neutral'],
    // A due time is an instant: 03:00 UTC on the 11th is the evening of the 10th here.
    ['2026-12-11T03:00:00+00:00', [2026, 11, 10, 9], 'Today', 'warning'],
  ])('labels %s seen at local %j as %s', (due, [y, m, d, h], text, tone) => {
    expect(dueLabel(due, new Date(y, m, d, h))).toEqual({ text, tone })
  })
})
