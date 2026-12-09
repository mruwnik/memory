import { useEffect, useCallback } from 'react'
import { useAuth } from '@/hooks/useAuth'

const parseServerSentEvents = async (response: Response): Promise<any> => {
  const reader = response.body?.getReader()
  const decoder = new TextDecoder()
  let buffer = '' // Buffer for incomplete lines
  const events: any[] = []

  if (reader) {
    try {
      while (true) {
        const { done, value } = await reader.read()
        if (done) {
          break
        }

        // Decode the chunk and add to buffer
        const chunk = decoder.decode(value, { stream: true })
        buffer += chunk

        // Process complete lines
        const lines = buffer.split('\n')

        // Keep the last line in buffer if it doesn't end with \n
        if (!buffer.endsWith('\n')) {
          buffer = lines.pop() || ''
        } else {
          buffer = ''
        }

        // Process each complete line to build SSE events
        let currentEvent: { event?: string; data?: string; id?: string } = {}

        for (const line of lines) {
          if (line.trim() === '') {
            // Empty line marks end of event
            if (currentEvent.data) {
              try {
                const parsed = JSON.parse(currentEvent.data)
                events.push(parsed)
              } catch (e) {
                console.warn('Failed to parse SSE event data:', currentEvent.data)
              }
            }
            currentEvent = {}
          } else if (line.startsWith('event: ')) {
            currentEvent.event = line.slice(7)
          } else if (line.startsWith('data: ')) {
            currentEvent.data = line.slice(6)
          } else if (line.startsWith('id: ')) {
            currentEvent.id = line.slice(4)
          }
          // Ignore other SSE fields like retry:
        }

        // Handle case where last event doesn't end with empty line
        if (buffer === '' && currentEvent.data) {
          try {
            const parsed = JSON.parse(currentEvent.data)
            events.push(parsed)
          } catch (e) {
            console.warn('Failed to parse final SSE event data:', currentEvent.data)
          }
        }
      }
    } catch (error) {
      console.error('Error reading SSE stream:', error)
      throw error
    } finally {
      reader.releaseLock()
    }
  }

  // For MCP, we expect one JSON-RPC response, so return the last/only event
  if (events.length === 0) {
    throw new Error('No valid SSE events received')
  }

  // Return the last event (which should be the JSON-RPC response)
  return events[events.length - 1]
}

const parseJsonRpcResponse = async (response: Response): Promise<any> => {
  const contentType = response.headers.get('content-type')
  if (contentType?.includes('text/event-stream')) {
    return parseServerSentEvents(response)
  }
  const text = await response.text()
  if (!text) {
    throw new Error('MCP server returned an empty response')
  }
  try {
    return JSON.parse(text)
  } catch {
    throw new Error(`MCP server returned non-JSON response: ${text.slice(0, 200)}`)
  }
}

const UNTRUSTED_PREAMBLE = /^Text inside <(untrusted_item_[0-9a-f]+)> blocks /
const ESCAPED_DELIMITER = /&lt;([\s/]*untrusted_item)/gi

/**
 * A tool result with the content of each untrusted block in place of the block
 * (parsed, for a field ending in .json), and the server's escaping undone. The
 * blocks tell agents data from orders; a person reading the UI needs the text as
 * written. Results without `untrusted` pass through.
 */
export const unwrapUntrusted = (result: any): any => {
  const tag = typeof result?.untrusted === 'string' ? UNTRUSTED_PREAMBLE.exec(result.untrusted)?.[1] : undefined
  if (!tag) return result
  const block = new RegExp(`^<${tag} id=\\S+ field=([A-Za-z0-9_.]+)>([\\s\\S]*)</${tag}>$`)
  const unwrap = (value: any): any => {
    if (typeof value === 'string') {
      const found = block.exec(value)
      if (!found) return value
      const text = found[2].replace(ESCAPED_DELIMITER, '<$1')
      return found[1].endsWith('.json') ? JSON.parse(text) : text
    }
    if (Array.isArray(value)) return value.map(unwrap)
    if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, unwrap(v)]))
    return value
  }
  return unwrap(Object.fromEntries(Object.entries(result).filter(([k]) => k !== 'untrusted')))
}

/** `status` is the HTTP status of a failed request; `denied` marks a tool-level access denial. */
export class MCPError extends Error {
  constructor(message: string, readonly status?: number, readonly denied = false) {
    super(message)
    this.name = 'MCPError'
  }
}

/** The caller can't see the thing: waiting or retrying won't change that. */
export const isForbiddenOrMissing = (e: unknown) =>
  e instanceof MCPError && (e.denied || e.status === 403 || e.status === 404)

export const useMCP = () => {
  const { apiCall, checkAuth } = useAuth()

  const mcpCall = useCallback(async <T = any[]>(method: string, params: any = {}): Promise<T> => {
    // Always POST to exactly /mcp — the tool is named in the JSON-RPC body.
    // fastmcp registers /mcp as an exact route, so subpaths 404.
    const response = await apiCall('/mcp', {
      method: 'POST',
      headers: {
        'Accept': 'application/json, text/event-stream',
      },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: Date.now(),
        method: "tools/call",
        params: {
          name: method,
          arguments: params,
        },
      }),
    })

    if (!response.ok) {
      let detail = response.statusText
      try {
        const body = await response.text()
        if (body) detail = `${detail}: ${body.slice(0, 200)}`
      } catch {
        // body already consumed or unreadable — fall back to statusText
      }
      throw new MCPError(`MCP call ${method} failed (${response.status}) ${detail}`, response.status)
    }

    const resp = await parseJsonRpcResponse(response)

    // JSON-RPC error envelope: {jsonrpc, id, error: {code, message, data}}
    if (resp?.error) {
      const {code, message, data} = resp.error
      throw new Error(`MCP ${method} error${code != null ? ` ${code}` : ''}: ${message ?? data ?? 'unknown error'}`)
    }

    const content = resp?.result?.content
    if (!Array.isArray(content)) {
      throw new Error(`MCP ${method} returned malformed response (no result.content)`)
    }

    if (resp.result.isError) {
      // FastMCP leads a raised error with which tool raised it, which the caller already knows.
      const text: string = (content[0]?.text ?? `${method} failed`).replace(/^Error calling tool '[^']*':\s*/, '')
      // The visibility middleware denies with "Access denied: <tool name>", which means nothing to a user.
      if (/^Access denied: [a-z_]+$/.test(text)) {
        throw new MCPError("You don't have permission for this. Ask an admin to grant you access.", undefined, true)
      }
      throw new MCPError(text)
    }

    return content.map((item: any) => {
      let parsed
      try {
        parsed = JSON.parse(item.text)
      } catch (e) {
        return item.text
      }
      return unwrapUntrusted(parsed)
    }) as T
  }, [apiCall])

  const listNotes = useCallback(async (path: string = "/") => {
    return await mcpCall('notes_note_files', { path })
  }, [mcpCall])

  const fetchFile = useCallback(async (filename: string) => {
    return await mcpCall('core_fetch_file', { filename })
  }, [mcpCall])

  const saveNote = useCallback(async (filename: string, content: string, subject?: string, createOnly = false) => {
    return await mcpCall('notes_upsert', {
      filename,
      content,
      create_only: createOnly,
      ...(subject ? { subject } : {}),
    })
  }, [mcpCall])

  const getTags = useCallback(async (): Promise<string[]> => {
    // FastMCP serializes an empty list as zero content blocks.
    return (await mcpCall<string[][]>('meta_get_tags'))[0] ?? []
  }, [mcpCall])

  const getSearchDefaults = useCallback(async (): Promise<Record<string, boolean>> => {
    return (await mcpCall('meta_get_search_defaults'))[0]
  }, [mcpCall])

  const getMetadataSchemas = useCallback(async () => {
    return (await mcpCall('meta_get_metadata_schemas'))[0]
  }, [mcpCall])

  const searchKnowledgeBase = useCallback(async (query: string, modalities: string[] = [], filters: Record<string, any> = {}, config: Record<string, any> = {}) => {
    const blocks = await mcpCall<any[]>('core_search', {
      query,
      filters,
      modalities,
      limit: config.limit ?? 20,
      previews: config.previews ?? false,
      use_scores: config.useScores ?? false,
      ...config.enhancements,
    })
    // A reply that isn't JSON comes back as text blocks, which the results view shows as they are.
    return blocks[0]?.results ?? blocks
  }, [mcpCall])

  useEffect(() => {
    checkAuth()
  }, [checkAuth])

  return {
    mcpCall,
    fetchFile,
    listNotes,
    saveNote,
    searchKnowledgeBase,
    getTags,
    getSearchDefaults,
    getMetadataSchemas,
  }
} 