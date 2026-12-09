import { beforeEach, describe, it, expect, vi } from 'vitest'
import { formatBytes, formatCost, localDate } from './format'

describe('formatCost', () => {
  it.each([
    [0, '$0.00'],
    [0.000228, '<$0.01'],
    ['0.000228', '<$0.01'],
    [0.01, '$0.01'],
    [1.23456, '$1.23'],
    [12, '$12.00'],
  ])('formats %j as %s', (amount, expected) => {
    expect(formatCost(amount)).toBe(expected)
  })
})

describe('formatBytes', () => {
  it.each([
    [0, '0 B'],
    [1023, '1023 B'],
    [1024, '1.0 KB'],
    [1536, '1.5 KB'],
    [5 * 1024 ** 2, '5.0 MB'],
    [3 * 1024 ** 5, '3072.0 TB'],
  ])('formats %d as %s', (bytes, expected) => {
    expect(formatBytes(bytes)).toBe(expected)
  })
})

describe('localDate', () => {
  beforeEach(() => {
    vi.stubEnv('TZ', 'America/Los_Angeles')
  })

  it('gives the local day, not the UTC one', () => {
    // 20:00 on 9 December in Los Angeles is already the 10th in UTC.
    expect(localDate(new Date(Date.UTC(2026, 11, 10, 4)))).toBe('2026-12-09')
  })
})
