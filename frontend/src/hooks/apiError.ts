interface ValidationError { loc?: (string | number)[]; msg?: string }

/** A failed request's reason, plus the reasons that name a request field, keyed by the field's name. */
export class ApiError extends Error {
  constructor(message: string, readonly fields: Record<string, string> = Object.create(null)) {
    super(message)
  }
}

// FastAPI puts the reason in `detail`: a string, or a list of validation errors for a 422
// (and for the 400s that point at one field).
const serverDetail = (body: unknown): { message: string; fields: Record<string, string> } => {
  const detail = (body as { detail?: unknown } | null)?.detail
  if (typeof detail === 'string') return { message: detail, fields: Object.create(null) }
  if (!Array.isArray(detail)) return { message: '', fields: Object.create(null) }
  const errors = detail as ValidationError[]
  // No prototype, so a field named like an Object method can't collide.
  const fields: Record<string, string> = Object.create(null)
  for (const { loc, msg } of errors) {
    // loc[0] is where the value came from (body, query, path); the rest is its path within it.
    const field = loc?.slice(1).join('.')
    if (!field || !msg) continue
    fields[field] = fields[field] ? `${fields[field]}; ${msg}` : msg
  }
  return { message: errors.map(d => d?.msg ?? String(d)).join('; '), fields }
}

/** An Error for a failed response that keeps the server's reason, so users can tell "not configured" from "denied" from "down". */
export const apiError = async (response: Response, fallback: string): Promise<ApiError> => {
  const body = await response.json().catch(() => null)
  // The request limiter's detail is the limit itself ("100 per 1 minute"), which reads as nonsense.
  const retryAfter = (body as { retry_after?: unknown } | null)?.retry_after
  if (response.status === 429 && typeof retryAfter === 'number') {
    return new ApiError(`Too many requests. Try again in ${retryAfter} seconds.`)
  }
  const { message, fields } = serverDetail(body)
  return new ApiError(message || `${fallback} (${response.status})`, fields)
}

type ApiCall = (endpoint: string, options?: RequestInit) => Promise<Response>

export interface JsonRequest {
  method?: string
  /** Sent as JSON. */
  body?: unknown
  /** Adds `user_id`, for an admin acting on another user's sources. */
  userId?: number
}

const send = async (apiCall: ApiCall, path: string, fallback: string, { method, body, userId }: JsonRequest) => {
  const url = userId === undefined ? path : `${path}${path.includes('?') ? '&' : '?'}user_id=${userId}`
  const response = await apiCall(url, {
    ...(method && { method }),
    ...(body !== undefined && { body: JSON.stringify(body) }),
  })
  if (!response.ok) throw await apiError(response, fallback)
  return response
}

/** A JSON request's parsed answer; a failure throws an ApiError carrying the server's reason. */
export const apiJson = async <T>(apiCall: ApiCall, path: string, fallback: string, request: JsonRequest = {}): Promise<T> =>
  (await send(apiCall, path, fallback, request)).json()

/** Like apiJson, for requests whose answer isn't read. */
export const apiSend = async (apiCall: ApiCall, path: string, fallback: string, request: JsonRequest = {}): Promise<void> => {
  await send(apiCall, path, fallback, request)
}
