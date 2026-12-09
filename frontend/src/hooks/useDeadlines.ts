import { useCallback } from 'react'
import { useMCP } from './useMCP'
import type { TaskPriority } from './useTasks'

export interface Deadline {
  id: number
  title: string
  date: string  // YYYY-MM-DD
  description: string | null
  priority: TaskPriority | null
  owner_id: number | null
  project_id: number | null
  sensitivity: string
  creator_id: number | null
  tags: string[]
  attachment_ids: number[]  // only items the caller can read
  editable: boolean
}

export interface DeadlineAttachment { id: number; modality: string; title: string | null }

export interface DeadlineForm {
  title: string
  date: string
  priority: TaskPriority | ''
  description: string
  tags: string[]
}

/** The most deadlines one listing returns. */
export const DEADLINE_LIMIT = 500

const sameTags = (a: string[], b: string[]) => a.length === b.length && a.every((t, i) => t === b[i])

export const useDeadlines = () => {
  const { mcpCall } = useMCP()

  const listDeadlines = useCallback(async ({ days, includePast }: { days: number; includePast: boolean }): Promise<Deadline[]> => {
    const result = await mcpCall<{ deadlines: Deadline[] }[]>('deadlines_list_upcoming', { days, include_past: includePast, limit: DEADLINE_LIMIT })
    return result[0]?.deadlines ?? []
  }, [mcpCall])

  const getAttachments = useCallback(async (id: number): Promise<DeadlineAttachment[]> => {
    const result = await mcpCall<{ attachments: DeadlineAttachment[] }[]>('deadlines_fetch', { deadline_id: id })
    return result[0]?.attachments ?? []
  }, [mcpCall])

  const createDeadline = useCallback(async (form: DeadlineForm) => {
    await mcpCall('deadlines_upsert', {
      title: form.title,
      date: form.date,
      priority: form.priority || undefined,
      description: form.description || undefined,
      tags: form.tags.length ? form.tags : undefined,
    })
  }, [mcpCall])

  /** Sends only what changed: the tool leaves omitted fields alone and needs `clear` to empty one. */
  const updateDeadline = useCallback(async (deadline: Deadline, form: DeadlineForm) => {
    const changed = <T,>(value: T, old: T) => (value === old ? undefined : value)
    const priority = changed(form.priority, deadline.priority ?? '')
    const description = changed(form.description, deadline.description ?? '')
    const clear = [priority === '' && 'priority', description === '' && 'description'].filter(Boolean)
    await mcpCall('deadlines_upsert', {
      deadline_id: deadline.id,
      title: changed(form.title, deadline.title),
      date: changed(form.date, deadline.date),
      priority: priority || undefined,
      description: description || undefined,
      tags: sameTags(form.tags, deadline.tags) ? undefined : form.tags,
      clear: clear.length ? clear : undefined,
    })
  }, [mcpCall])

  const deleteDeadline = useCallback(async (id: number) => {
    await mcpCall('deadlines_delete', { deadline_id: id })
  }, [mcpCall])

  const detachItem = useCallback(async (deadlineId: number, itemId: number) => {
    await mcpCall('deadlines_detach', { deadline_id: deadlineId, source_item_ids: [itemId] })
  }, [mcpCall])

  return { listDeadlines, getAttachments, createDeadline, updateDeadline, deleteDeadline, detachItem }
}
