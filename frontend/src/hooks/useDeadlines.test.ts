import { describe, it, expect, beforeEach } from 'vitest'
import { renderHook } from '@testing-library/react'
import { useDeadlines, type Deadline } from './useDeadlines'
import { mockFetchRoutes, setAuthCookies, clearCookies } from '@/test/utils'
import { mcpResult, mcpArgsAt, mcpToolAt } from './mcpEnvelope.testhelper'

const setup = () => renderHook(() => useDeadlines()).result.current

beforeEach(() => {
  clearCookies()
  setAuthCookies()
})

const deadline: Deadline = {
  id: 7, title: 'Grant', date: '2027-01-15', description: 'Draft due', priority: 'high',
  owner_id: null, project_id: null, sensitivity: 'basic', creator_id: 1, tags: ['work'], attachment_ids: [3], editable: true,
}
const form = { title: 'Grant', date: '2027-01-15', priority: 'high' as const, description: 'Draft due', tags: ['work'] }

describe('useDeadlines', () => {
  it('lists the window it is asked for', async () => {
    const fetchMock = mockFetchRoutes({ deadlines_list_upcoming: mcpResult({ deadlines: [deadline] }) })

    expect(await setup().listDeadlines({ days: 90, includePast: true })).toEqual([deadline])
    expect(mcpArgsAt(fetchMock)).toMatchObject({ days: 90, include_past: true })
  })

  it('creates without the optional fields left empty', async () => {
    const fetchMock = mockFetchRoutes({ deadlines_upsert: mcpResult(deadline) })

    await setup().createDeadline({ title: 'Trip', date: '2027-02-01', priority: '', description: '', tags: [] })

    expect(mcpToolAt(fetchMock)).toBe('deadlines_upsert')
    expect(mcpArgsAt(fetchMock)).toEqual({ title: 'Trip', date: '2027-02-01' })
  })

  it.each([
    ['nothing when nothing changed', form, { deadline_id: 7 }],
    ['changed fields only', { ...form, title: 'Grant v2', tags: [] }, { deadline_id: 7, title: 'Grant v2', tags: [] }],
    ['emptied priority and description as clears', { ...form, priority: '' as const, description: '' },
      { deadline_id: 7, clear: ['priority', 'description'] }],
  ])('updates %s', async (_, edited, expected) => {
    const fetchMock = mockFetchRoutes({ deadlines_upsert: mcpResult(deadline) })

    await setup().updateDeadline(deadline, edited)

    expect(mcpArgsAt(fetchMock)).toEqual(expected)
  })

  it('detaches one item', async () => {
    const fetchMock = mockFetchRoutes({ deadlines_detach: mcpResult({ detached: 1 }) })

    await setup().detachItem(7, 3)

    expect(mcpArgsAt(fetchMock)).toEqual({ deadline_id: 7, source_item_ids: [3] })
  })
})
