import { useCallback } from 'react'
import { useAuth } from './useAuth'
import { useMCP } from './useMCP'
import { apiError } from './apiError'

export interface Report {
  id: number
  title: string | null
  filename: string | null
  tags: string[]
  inserted_at: string | null
  modality: string
  mime_type: string | null
  size: number | null
  preview: string | null
  metadata: {
    report_title?: string | null
    report_format?: string
    allow_scripts?: boolean
    allowed_connect_urls?: string[] | null
    [key: string]: any
  } | null
}

// core_list_items' largest page.
const LIST_PAGE = 200

export const useReports = () => {
  const { mcpCall } = useMCP()
  const { apiCall } = useAuth()

  // Every report: the page lists them all and selects one by id.
  const listReports = useCallback(async (): Promise<Report[]> => {
    const reports: Report[] = []
    for (let offset = 0; ; offset += LIST_PAGE) {
      const result = await mcpCall('core_list_items', {
        item_types: ['report'],
        limit: LIST_PAGE,
        offset,
        sort_by: 'inserted_at',
        sort_order: 'desc',
        include_metadata: true,
        include_total: false,
      })
      const page = result?.[0]
      reports.push(...(page?.items ?? []))
      if (!page?.has_more) return reports
    }
  }, [mcpCall])

  const createReport = useCallback(async (
    title: string,
    content: string,
    tags?: string[],
    filename?: string,
    allow_scripts?: boolean,
    allowed_connect_urls?: string[]
  ) => {
    const result = await mcpCall('reports_upsert', {
      title,
      content,
      tags,
      filename,
      allow_scripts,
      allowed_connect_urls,
    })
    return result?.[0]
  }, [mcpCall])

  const uploadReport = useCallback(async (
    file: File,
    title?: string,
    tags?: string,
    allow_scripts?: boolean,
    allowed_connect_urls?: string[]
  ) => {
    const formData = new FormData()
    formData.append('file', file)
    if (title) formData.append('title', title)
    if (tags) formData.append('tags', tags)
    if (allow_scripts) formData.append('allow_scripts', 'true')
    if (allowed_connect_urls?.length) {
      formData.append('allowed_connect_urls', allowed_connect_urls.join(','))
    }
    const response = await apiCall('/reports/upload', {
      method: 'POST',
      body: formData,
    })
    if (!response.ok) throw await apiError(response, 'Upload failed')
    return response.json()
  }, [apiCall])

  const deleteReport = useCallback(async (reportId: number) => {
    const result = await mcpCall('reports_delete', { report_id: reportId })
    return result?.[0]
  }, [mcpCall])

  return { listReports, createReport, uploadReport, deleteReport }
}
