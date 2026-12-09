import { describe, it, expect, beforeEach } from 'vitest'
import { renderHook } from '@testing-library/react'
import { useReports } from './useReports'
import {
  mcpToolFromRequest,
  mockFetch,
  mockResponse,
  MockResponseInit,
  setAuthCookies,
  clearCookies,
} from '@/test/utils'
import { mcpResult } from './mcpEnvelope.testhelper'

beforeEach(() => {
  clearCookies()
  setAuthCookies()
})

function routeMcp(resp: MockResponseInit) {
  return mockFetch(async (input) => {
    if (String(input).endsWith('/auth/me')) return mockResponse({ json: {} })
    return mockResponse(resp)
  })
}

function mcpArgs(fetchMock: ReturnType<typeof mockFetch>, tool: string) {
  const call = fetchMock.mock.calls.find((c) => mcpToolFromRequest(c[0], c[1]) === tool)
  return JSON.parse(call?.[1]?.body as string).params.arguments
}

const reportItem = {
  id: 1,
  title: 'R',
  filename: 'r.html',
  tags: [],
  inserted_at: null,
  modality: 'doc',
  mime_type: null,
  size: null,
  preview: null,
  metadata: { report_format: 'html' },
}

describe('useReports.listReports', () => {
  it('asks for reports only and follows has_more to the last page', async () => {
    const pages = [
      { items: [reportItem], has_more: true },
      { items: [{ ...reportItem, id: 2 }], has_more: false },
    ]
    const fetchMock = mockFetch(async (input, init) => {
      if (String(input).endsWith('/auth/me')) return mockResponse({ json: {} })
      const { offset } = JSON.parse(init?.body as string).params.arguments
      return mockResponse(mcpResult(pages[offset / 200]))
    })
    const { result } = renderHook(() => useReports())

    const reports = await result.current.listReports()

    expect(reports.map(r => r.id)).toEqual([1, 2])
    const calls = fetchMock.mock.calls.filter((c) => mcpToolFromRequest(c[0], c[1]) === 'core_list_items')
    expect(calls.map(c => JSON.parse(c[1]?.body as string).params.arguments)).toEqual([0, 200].map(offset => ({
      item_types: ['report'],
      limit: 200,
      offset,
      sort_by: 'inserted_at',
      sort_order: 'desc',
      include_metadata: true,
      include_total: false,
    })))
  })

  it('returns an empty array when result is null', async () => {
    routeMcp(mcpResult(null))
    const { result } = renderHook(() => useReports())
    await expect(result.current.listReports()).resolves.toEqual([])
  })

  it('returns an empty array when items is missing', async () => {
    routeMcp(mcpResult({}))
    const { result } = renderHook(() => useReports())
    await expect(result.current.listReports()).resolves.toEqual([])
  })
})

describe('useReports.createReport', () => {
  it('forwards all arguments to reports_upsert and returns first result', async () => {
    const fetchMock = routeMcp(mcpResult({ id: 10 }))
    const { result } = renderHook(() => useReports())
    const got = await result.current.createReport('Title', 'body', ['t'], 'f.html', true, [
      'https://x.com',
    ])
    expect(got).toEqual({ id: 10 })
    expect(mcpArgs(fetchMock, 'reports_upsert')).toEqual({
      title: 'Title',
      content: 'body',
      tags: ['t'],
      filename: 'f.html',
      allow_scripts: true,
      allowed_connect_urls: ['https://x.com'],
    })
  })
})

describe('useReports.uploadReport', () => {
  it('builds FormData with optional fields and posts to /reports/upload', async () => {
    const fetchMock = mockFetch(async (input) => {
      if (String(input).endsWith('/auth/me')) return mockResponse({ json: {} })
      return mockResponse({ json: { id: 1 } })
    })
    const { result } = renderHook(() => useReports())
    const file = new File(['x'], 'r.html')
    const got = await result.current.uploadReport(file, 'My Title', 'a,b', true, [
      'https://x.com',
      'https://y.com',
    ])
    expect(got).toEqual({ id: 1 })
    const call = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('/reports/upload'))
    expect(call?.[1]?.method).toBe('POST')
    const fd = call?.[1]?.body as FormData
    expect(fd.get('title')).toBe('My Title')
    expect(fd.get('tags')).toBe('a,b')
    expect(fd.get('allow_scripts')).toBe('true')
    expect(fd.get('allowed_connect_urls')).toBe('https://x.com,https://y.com')
  })

  it('omits optional fields when not provided', async () => {
    const fetchMock = mockFetch(async (input) => {
      if (String(input).endsWith('/auth/me')) return mockResponse({ json: {} })
      return mockResponse({ json: { id: 2 } })
    })
    const { result } = renderHook(() => useReports())
    await result.current.uploadReport(new File(['x'], 'r.html'))
    const call = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('/reports/upload'))
    const fd = call?.[1]?.body as FormData
    expect(fd.get('title')).toBeNull()
    expect(fd.get('tags')).toBeNull()
    expect(fd.get('allow_scripts')).toBeNull()
    expect(fd.get('allowed_connect_urls')).toBeNull()
  })

  it('throws data.detail when upload fails', async () => {
    mockFetch(async (input) => {
      if (String(input).endsWith('/auth/me')) return mockResponse({ json: {} })
      return mockResponse({ status: 400, json: { detail: 'bad file' } })
    })
    const { result } = renderHook(() => useReports())
    await expect(result.current.uploadReport(new File(['x'], 'r.html'))).rejects.toThrow('bad file')
  })

  it('throws default message when no detail', async () => {
    mockFetch(async (input) => {
      if (String(input).endsWith('/auth/me')) return mockResponse({ json: {} })
      return mockResponse({ status: 500, json: {} })
    })
    const { result } = renderHook(() => useReports())
    await expect(result.current.uploadReport(new File(['x'], 'r.html'))).rejects.toThrow('Upload failed')
  })
})

describe('useReports.deleteReport', () => {
  it('calls reports_delete with report_id and returns the data', async () => {
    const fetchMock = routeMcp(mcpResult({ status: 'deleted' }))
    const { result } = renderHook(() => useReports())
    const got = await result.current.deleteReport(7)
    expect(got).toEqual({ status: 'deleted' })
    expect(mcpArgs(fetchMock, 'reports_delete')).toEqual({ report_id: 7 })
  })

})

