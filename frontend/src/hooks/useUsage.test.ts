import { describe, it, expect, beforeEach } from 'vitest'
import { renderHook } from '@testing-library/react'
import { useUsage } from './useUsage'
import { setAuthCookies, clearCookies, mockFetch, mockResponse } from '@/test/utils'

beforeEach(() => {
  clearCookies()
  setAuthCookies()
})

function setup() {
  return renderHook(() => useUsage()).result.current
}

function callTo(fetchMock: ReturnType<typeof mockFetch>, substr: string) {
  const call = fetchMock.mock.calls.find((c) => String(c[0]).includes(substr))
  return { url: String(call?.[0]), init: call?.[1] }
}

// parseJsonResponse requires a content-type: application/json header.
const JSON_HEADERS = { 'content-type': 'application/json' }

function mockJson(json: unknown, status = 200) {
  return mockFetch(async () => mockResponse({ status, json, headers: JSON_HEADERS }))
}

describe('useUsage getUsage', () => {
  it('serializes grouping, interval, window and user', async () => {
    const fetchMock = mockJson({ data: [] })
    const from = new Date('2026-10-01T00:00:00.000Z')
    const to = new Date('2026-10-08T00:00:00.000Z')
    await setup().getUsage({ groupBy: ['model', 'user'], interval: 'week', from, to, userId: 3 })
    const url = new URL(callTo(fetchMock, '/usage?').url, 'http://x')
    expect(url.searchParams.getAll('group_by')).toEqual(['model', 'user'])
    expect(url.searchParams.get('interval')).toBe('week')
    expect(url.searchParams.get('from')).toBe(from.toISOString())
    expect(url.searchParams.get('to')).toBe(to.toISOString())
    expect(url.searchParams.get('user_id')).toBe('3')
  })

  it('throws the server reason on non-ok', async () => {
    mockJson({ detail: 'nope' }, 422)
    await expect(setup().getUsage()).rejects.toThrow('nope')
  })
})

describe('useUsage getRawEvents', () => {
  it('returns the parsed raw response with no filters', async () => {
    const payload = {
      total: 0,
      offset: 0,
      limit: 100,
      from: 'a',
      to: 'b',
      events: [],
    }
    const fetchMock = mockJson(payload)
    const r = await setup().getRawEvents()
    expect(r).toEqual(payload)
    const { url } = callTo(fetchMock, '/usage/raw')
    expect(url).not.toContain('event_type')
  })

  it('serializes every supplied filter into query params', async () => {
    const fetchMock = mockJson({ events: [] })
    const from = new Date('2024-01-01T00:00:00.000Z')
    const to = new Date('2024-01-02T00:00:00.000Z')
    await setup().getRawEvents({
      eventType: ['metric', 'log'],
      name: 'Bash',
      sessionId: 's1',
      source: 'cli',
      from,
      to,
      limit: 50,
      offset: 10,
      apiKeyId: 4,
      userId: 7,
    })
    const { url } = callTo(fetchMock, '/usage/raw')
    expect(url).toContain('event_type=metric&event_type=log')
    expect(url).toContain('name=Bash')
    expect(url).toContain('session_id=s1')
    expect(url).toContain('source=cli')
    expect(url).toContain(`from=${encodeURIComponent(from.toISOString())}`)
    expect(url).toContain(`to=${encodeURIComponent(to.toISOString())}`)
    expect(url).toContain('limit=50')
    expect(url).toContain('offset=10')
    expect(url).toContain('api_key_id=4')
    expect(url).toContain('user_id=7')
  })

  it('includes user_id=0 because the check is undefined, not falsy', async () => {
    const fetchMock = mockJson({ events: [] })
    await setup().getRawEvents({ userId: 0 })
    expect(callTo(fetchMock, '/usage/raw').url).toContain('user_id=0')
  })

  it('throws a status-bearing error on non-ok', async () => {
    mockJson({}, 503)
    await expect(setup().getRawEvents()).rejects.toThrow('Failed to fetch telemetry events (503)')
  })

  it('throws when the content-type is not JSON', async () => {
    mockFetch(async () =>
      mockResponse({ status: 200, text: '<html>oops</html>', headers: { 'content-type': 'text/html' } }),
    )
    await expect(setup().getRawEvents()).rejects.toThrow(/Expected JSON response but got text\/html/)
  })
})

describe('useUsage getMetrics', () => {
  it('always sets the metric param and appends each group_by', async () => {
    const fetchMock = mockJson({ metric: 'token.usage', data: [] })
    await setup().getMetrics('token.usage', {
      granularity: 60,
      source: 'cli',
      groupBy: ['session_id', 'tool_name'],
      apiKeyId: 4,
      userId: 3,
    })
    const { url } = callTo(fetchMock, '/usage/metrics')
    expect(url).toContain('metric=token.usage')
    expect(url).toContain('granularity=60')
    expect(url).toContain('source=cli')
    expect(url).toContain('group_by=session_id')
    expect(url).toContain('group_by=tool_name')
    expect(url).toContain('api_key_id=4')
    expect(url).toContain('user_id=3')
  })

  it('omits optional params when not supplied', async () => {
    const fetchMock = mockJson({ data: [] })
    await setup().getMetrics('cost.usage')
    const { url } = callTo(fetchMock, '/usage/metrics')
    expect(url).toContain('metric=cost.usage')
    expect(url).not.toContain('granularity')
    expect(url).not.toContain('group_by')
  })

  it('throws a status-bearing error on non-ok', async () => {
    mockJson({}, 500)
    await expect(setup().getMetrics('x')).rejects.toThrow('Failed to fetch telemetry metrics (500)')
  })
})

describe('useUsage getToolUsage', () => {
  it('hits the tool-usage endpoint and returns the parsed response', async () => {
    const payload = { from_time: 'a', to_time: 'b', session_count: 2, tools: [] }
    const fetchMock = mockJson(payload)
    const r = await setup().getToolUsage({ userId: 9 })
    expect(r).toEqual(payload)
    const { url } = callTo(fetchMock, '/usage/tools')
    expect(url).toContain('user_id=9')
  })

  it('throws a status-bearing error on non-ok', async () => {
    mockJson({}, 502)
    await expect(setup().getToolUsage()).rejects.toThrow('Failed to fetch tool usage (502)')
  })
})

describe('useUsage getSessionStats', () => {
  it('fetches server-aggregated sessions with every filter', async () => {
    const payload = { from_time: 'a', to_time: 'b', sessions: [] }
    const fetchMock = mockJson(payload)
    const r = await setup().getSessionStats({ apiKeyId: 4, userId: 9 })
    expect(r).toEqual(payload)
    const { url } = callTo(fetchMock, '/usage/sessions')
    expect(url).toContain('api_key_id=4')
    expect(url).toContain('user_id=9')
  })

  it('throws a status-bearing error on non-ok', async () => {
    mockJson({}, 500)
    await expect(setup().getSessionStats()).rejects.toThrow('Failed to fetch session stats (500)')
  })
})

describe('useUsage getApiKeysWithTelemetry', () => {
  it('returns the keys for the selected user', async () => {
    const keys = [{ id: 4, name: 'laptop', key_type: 'internal', user_id: 9, revoked: false }]
    const fetchMock = mockJson(keys)
    const r = await setup().getApiKeysWithTelemetry(9)
    expect(r).toEqual(keys)
    expect(callTo(fetchMock, '/usage/api-keys').url).toContain('user_id=9')
  })
})
