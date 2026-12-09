import { useCallback, useEffect, useRef, useState, type ComponentProps, type RefObject } from 'react'
import type { EmailAccountTestResult, PushHealth, SyncStatus } from '../../hooks/useSources'
import { useModule } from '@/hooks/useModule'
import { useProjects, type Project } from '@/hooks/useProjects'
import { MCPError } from '@/hooks/useMCP'
import { formatUserDate, formatUserDateTime } from '@/utils/timezones'
import { Badge, Button, ConfirmButton, Field, FieldRow, FormActions, Input, Modal, Notice, Row, RowError, Select, Fieldset, NewTabLink } from '@/components/shared/ui'

/** A number input's state: '' while cleared, so editing never snaps back to a default. */
export const numberValue = (value: string): number | '' => value === '' ? '' : Number(value)

// Format relative time
export const formatRelativeTime = (dateString: string | null): string => {
  if (!dateString) return 'Never'
  const date = new Date(dateString)
  const now = new Date()
  const diffMs = now.getTime() - date.getTime()
  const diffMins = Math.floor(diffMs / 60000)
  const diffHours = Math.floor(diffMins / 60)
  const diffDays = Math.floor(diffHours / 24)

  if (diffMins < 1) return 'Just now'
  if (diffMins < 60) return `${diffMins}m ago`
  if (diffHours < 24) return `${diffHours}h ago`
  if (diffDays < 7) return `${diffDays}d ago`
  return formatUserDate(date)
}

export const StatusBadge = ({ active }: { active: boolean }) => (
  <Badge tone={active ? 'success' : 'neutral'}>{active ? 'Active' : 'Inactive'}</Badge>
)

const SHORT_ERROR = 200

/** A source whose sync stores items without some fields says so, rather than failing. */
type SyncState = SyncStatus & { sync_incomplete?: boolean }

const syncLabel = (status: SyncState) => status.sync_incomplete ? 'Sync incomplete' : 'Sync failing'

const failingSince = (status: SyncState) => {
  const since = status.sync_failing_since
  if (!since) return syncLabel(status)
  const at = new Date(since)
  const ago = formatRelativeTime(since)
  // Beyond a week formatRelativeTime gives the bare date, which `at` already shows.
  const suffix = ago === formatUserDate(at) ? '' : ` (${ago})`
  return `${syncLabel(status)} since ${formatUserDateTime(at)}${suffix}`
}

/** Flags a source whose latest sync failed or was incomplete, for a Row's badges. */
export const SyncFailingBadge = ({ status }: { status: SyncState }) =>
  status.sync_error ? <Badge tone={status.sync_incomplete ? 'warning' : 'danger'}>{syncLabel(status)}</Badge> : null

/** Why a source's push channel stops delivering, for a PushMissedBadge. */
export const PUSH_CAUSES = {
  github: 'the webhook was deleted or disabled on GitHub, its secret was rotated outside Memory, or a proxy blocks /github/webhook/',
  slack: "the app's event subscriptions were turned off, its bot left the channels, or a proxy blocks /slack/events/",
  transcripts: "the webhook was removed in the provider's settings, or its secret was rotated outside Memory",
  discord: "the app's event webhook was turned off in the Discord developer portal, or a proxy blocks the events URL",
}

/** Flags a source whose push channel polling caught missing events, for a Row's badges. */
export const PushMissedBadge = ({ status, causes }: { status: PushHealth; causes: string }) => {
  if (!status.push_missing_since) return null
  const since = formatUserDateTime(new Date(status.push_missing_since))
  const tip = `Push missed events since ${since}; last miss ${formatRelativeTime(status.push_last_miss_at)}. Likely causes: ${causes}.`
  return <Badge tone="warning" title={tip}><span aria-hidden="true">⚠ </span>Missing events</Badge>
}

export type PushSetup = 'ok' | 'none' | 'error'
export type PushDeliveries = PushHealth & { last_event_at: string | null }

/** A push channel at a glance, on the row of every source that has one. `deliveries`
 * is left out where Memory doesn't track what arrives. `detail` leads the tooltip, or for
 * 'none' replaces it, since how changes arrive without push differs per source. */
export const PushBadge = ({ setup, deliveries, causes, detail }: {
  setup: PushSetup
  deliveries?: PushDeliveries
  causes: string
  detail?: string
}) => {
  const tip = (text: string) => [detail, text].filter(Boolean).join(' ')
  if (setup === 'none') return <Badge tone="neutral" title={detail ?? 'Changes arrive with the next poll.'}>No webhook</Badge>
  if (setup === 'error') return <Badge tone="danger" title={tip('Open the webhook settings for why.')}>Webhook error</Badge>
  if (!deliveries) return <Badge tone="info" title={tip("Memory doesn't track deliveries for this source.")}>Webhook set</Badge>
  if (deliveries.push_missing_since) return <PushMissedBadge status={deliveries} causes={causes} />
  if (deliveries.push_stale) {
    return <Badge tone="warning" title={tip(`No event lately (last ${formatRelativeTime(deliveries.last_event_at)}): a quiet source, or ${causes}.`)}>No recent events</Badge>
  }
  return <Badge tone="success" title={tip(`Last event ${formatRelativeTime(deliveries.last_event_at)}.`)}>Webhook active</Badge>
}

/** The latest sync error and when the failing streak began, for a Row's body. */
export const SyncFailure = ({ status }: { status: SyncState }) => {
  const [full, setFull] = useState(false)
  const error = status.sync_error
  if (!error) return null
  // Errors run to 1000 characters and would otherwise bury the row's actions.
  const long = error.length > SHORT_ERROR
  return (
    <RowError>
      {failingSince(status)}: {long && !full ? `${error.slice(0, SHORT_ERROR)}…` : error}
      {long && <> <Button variant="link" size="sm" onClick={() => setFull(!full)}>{full ? 'Show less' : 'Show full error'}</Button></>}
    </RowError>
  )
}

/** The row action that stops or restarts collection for a source shown with a StatusBadge. */
export const PauseButton = ({ active, onClick, disabled }: { active: boolean; onClick: () => void; disabled?: boolean }) => (
  <Button size="sm" onClick={onClick} disabled={disabled}>{active ? 'Pause' : 'Resume'}</Button>
)

const SETTLE_MS = 600

/**
 * A row setting saved from a native select once the user settles on it. Arrow keys on a closed
 * select fire a change per option passed, and each save is an access change, so only the value
 * left for SETTLE_MS, or held when focus leaves, is committed. A failed save shows the stored value again.
 */
const useSettled = <T,>(value: T, commit: (value: T) => unknown) => {
  const [draft, setDraft] = useState(value)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const latest = useRef({ draft: value, value, commit })
  latest.current = { ...latest.current, value, commit }

  useEffect(() => {
    if (timer.current === undefined) setDraft(value)
  }, [value])

  const flush = () => {
    if (timer.current === undefined) return
    clearTimeout(timer.current)
    timer.current = undefined
    const { draft, value, commit } = latest.current
    if (draft === value) return
    // Callers report failure either by rejecting or, through useSubmit, by resolving false.
    const reset = () => setDraft(latest.current.value)
    Promise.resolve(commit(draft)).then(ok => { if (ok === false) reset() }, reset)
  }
  useEffect(() => flush, [])

  const change = (next: T) => {
    setDraft(next)
    latest.current.draft = next
    clearTimeout(timer.current)
    timer.current = setTimeout(flush, SETTLE_MS)
  }
  return { draft, change, flush }
}

const COLLECT_CHOICES = { inherit: null, collect: true, skip: false } as const

/** A chat channel's collection override: inherit the workspace/server setting, or force it on or off. */
export const CollectSelect = ({ value, inherited, disabled, busy, onChange }: {
  value: boolean | null
  inherited: boolean
  disabled?: boolean
  /** A save is in flight: the select stays usable, so a keyboard user's next step isn't dropped. */
  busy?: boolean
  onChange: (value: boolean | null) => unknown
}) => {
  const { draft, change, flush } = useSettled(value, onChange)
  return (
    <Select className="w-auto py-1 text-xs" aria-label="Collect messages" title="Collect messages" disabled={disabled} aria-busy={busy}
      value={draft === null ? 'inherit' : draft ? 'collect' : 'skip'} onBlur={flush}
      onChange={e => change(COLLECT_CHOICES[e.target.value as keyof typeof COLLECT_CHOICES])}>
      <option value="inherit">Inherit ({inherited ? 'collect' : 'skip'})</option>
      <option value="collect">Collect</option>
      <option value="skip">Skip</option>
    </Select>
  )
}

/**
 * SubList `empty` and `footer` for a nested list loaded on expand: `items` is undefined while
 * loading and an Error when the load failed.
 */
export const lazySubList = (items: unknown[] | Error | undefined, noun: string, onRetry: () => void) => ({
  empty: items === undefined ? `Loading ${noun}...` : !(items instanceof Error) && `No ${noun}`,
  footer: items instanceof Error && <Notice tone="error" onRetry={onRetry}>Couldn't load {noun}: {items.message}</Notice>,
})

/**
 * Opens a popup for a URL that is only known after an await. Call it inside the click handler:
 * browsers allow a popup only during the click, so the window opens blank first. Resolves to the
 * URL when the browser blocked the popup, for the caller to offer as a link. `noopener` can't be
 * a window feature here (window.open would return null), so a popup that doesn't need its opener
 * passes keepOpener = false to drop it before navigating.
 */
export const openPopup = async (getUrl: () => Promise<string>, features = 'width=600,height=700', keepOpener = true) => {
  const popup = window.open('', '_blank', features)
  let url: string
  try {
    url = await getUrl()
  } catch (e) {
    popup?.close()
    throw e
  }
  if (popup && !popup.closed) {
    if (!keepOpener) popup.opener = null
    popup.location.href = url
  }
  return { blockedUrl: popup ? null : url }
}

/** Offers a blocked popup's URL as a link. */
export const PopupBlockedNotice = ({ url, label, onDismiss }: { url: string | null; label: string; onDismiss: () => void }) => url ? (
  <Notice tone="warning" onDismiss={onDismiss}>
    Your browser blocked the popup. <NewTabLink href={url} className="underline font-medium">{label}</NewTabLink>
  </Notice>
) : null

// Sync Button
interface SyncButtonProps {
  onSync: () => Promise<unknown>
  disabled?: boolean
  label?: string
}

export const SyncButton = ({ onSync, disabled, label = 'Sync' }: SyncButtonProps) => {
  const [syncing, setSyncing] = useState(false)

  const handleSync = async () => {
    setSyncing(true)
    try {
      await onSync()
    } finally {
      setSyncing(false)
    }
  }

  return (
    <Button size="sm"
      onClick={handleSync}
      disabled={disabled || syncing}
    >
      {syncing ? 'Syncing...' : label}
    </Button>
  )
}

// Test Connection Button (with inline result)
interface TestConnectionButtonProps {
  onTest: () => Promise<EmailAccountTestResult>
  onResult?: (result: EmailAccountTestResult) => void
  disabled?: boolean
}

export const TestConnectionButton = ({ onTest, onResult, disabled }: TestConnectionButtonProps) => {
  const [testing, setTesting] = useState(false)
  const [result, setResult] = useState<{ status: string; message: string } | null>(null)

  const handleTest = async () => {
    setTesting(true)
    setResult(null)
    try {
      const res = await onTest()
      setResult(res)
      onResult?.(res)
    } catch (e) {
      setResult({ status: 'error', message: e instanceof Error ? e.message : 'Connection failed' })
    } finally {
      setTesting(false)
    }
  }

  return (
    <div className="space-y-2">
      <Button size="sm"
        type="button"
        onClick={handleTest}
        disabled={disabled || testing}
      >
        {testing ? 'Testing…' : 'Test connection'}
      </Button>
      {result && <Notice tone={result.status === 'success' ? 'success' : 'error'}>{result.message}</Notice>}
    </div>
  )
}

// Tags Input
interface TagsInputProps {
  tags: string[]
  onChange: (tags: string[]) => void
  placeholder?: string
  /** Set by Field so its label and hint reach the text input. */
  id?: string
  'aria-describedby'?: string
}

export const TagsInput = ({ tags, onChange, placeholder = 'Add tag...', id, 'aria-describedby': describedBy }: TagsInputProps) => {
  const [input, setInput] = useState('')

  const addTag = () => {
    const trimmed = input.trim()
    if (trimmed && !tags.includes(trimmed)) {
      onChange([...tags, trimmed])
      setInput('')
    }
  }

  const removeTag = (tag: string) => {
    onChange(tags.filter(t => t !== tag))
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter') {
      e.preventDefault()
      addTag()
    }
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-1">
        {tags.map(tag => (
          <span key={tag} className="bg-slate-100 text-slate-700 pl-2 rounded text-sm flex items-center gap-0.5">
            {tag}
            <button
              type="button"
              onClick={() => removeTag(tag)}
              aria-label={`Remove tag ${tag}`}
              className="px-1.5 py-0.5 max-sm:px-2.5 max-sm:py-2 rounded leading-none text-slate-500 hover:text-slate-700 hover:bg-slate-200"
            >
              &times;
            </button>
          </span>
        ))}
      </div>
      <Input
        id={id}
        aria-describedby={describedBy}
        type="text"
        value={input}
        onChange={e => setInput(e.target.value)}
        onKeyDown={handleKeyDown}
        onBlur={addTag}
        placeholder={placeholder}
      />
    </div>
  )
}

// Interval Input (minutes)
interface IntervalInputProps {
  value: number
  onChange: (value: number) => void
  label?: string
  hint?: string
}

export const IntervalInput = ({ value, onChange, label = 'Check interval', hint }: IntervalInputProps) => {
  const hours = Math.floor(value / 60)
  const minutes = value % 60

  const setHours = (h: number) => onChange(h * 60 + minutes)
  const setMinutes = (m: number) => onChange(hours * 60 + m)

  return (
    <Fieldset legend={label} hint={hint}>
      <div className="flex items-center gap-2">
        <Input
          type="number"
          min="0"
          aria-label="Hours"
          value={hours}
          onChange={e => setHours(parseInt(e.target.value) || 0)}
          className="w-16 text-center"
        />
        <span aria-hidden="true" className="text-slate-500">h</span>
        <Input
          type="number"
          min="0"
          max="59"
          aria-label="Minutes"
          value={minutes}
          onChange={e => setMinutes(parseInt(e.target.value) || 0)}
          className="w-16 text-center"
        />
        <span aria-hidden="true" className="text-slate-500">m</span>
      </div>
    </Fieldset>
  )
}

/** How often and how much a polled source is fetched. Only the knobs present in the value are shown. */
export interface SyncSchedule {
  check_interval: number
  ingest_delay?: number
  days_back?: number | ''
  max_items?: number | ''
}

export const SyncScheduleFields = <T extends SyncSchedule>({ value, onChange }: { value: T; onChange: (value: T) => void }) => {
  const set = (patch: Partial<SyncSchedule>) => onChange({ ...value, ...patch })
  return (
    <>
      <IntervalInput label="Sync every" value={value.check_interval} onChange={check_interval => set({ check_interval })} />
      {value.ingest_delay !== undefined && (
        <IntervalInput
          label="Wait before ingesting"
          hint="Time after publication before a new item is fetched, e.g. until a paywall lifts. 0 fetches it right away."
          value={value.ingest_delay}
          onChange={ingest_delay => set({ ingest_delay })}
        />
      )}
      {(value.days_back !== undefined || value.max_items !== undefined) && (
        <FieldRow>
          {value.days_back !== undefined && (
            <Field label="Look back (days)">
              <Input type="number" min={0} required value={value.days_back} onChange={e => set({ days_back: numberValue(e.target.value) })} />
            </Field>
          )}
          {value.max_items !== undefined && (
            <Field label="Max items per sync">
              <Input type="number" min={1} required value={value.max_items} onChange={e => set({ max_items: numberValue(e.target.value) })} />
            </Field>
          )}
        </FieldRow>
      )}
    </>
  )
}

/** A row action that edits a source's sync schedule, for sources without an edit form. */
export const ScheduleButton = <T extends SyncSchedule>({ schedule, onSave }: { schedule: T; onSave: (schedule: T) => Promise<unknown> }) => {
  const [draft, setDraft] = useState<T | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const close = () => { setDraft(null); setError(null) }
  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!draft) return
    setSaving(true)
    setError(null)
    try {
      await onSave(draft)
      close()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save')
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Button size="sm" onClick={() => setDraft(schedule)}>Schedule</Button>
      {draft && (
        <Modal title="Sync schedule" onClose={close} size="sm">
          <form onSubmit={submit} className="space-y-4">
            {error && <Notice tone="error">{error}</Notice>}
            <SyncScheduleFields value={draft} onChange={setDraft} />
            <FormActions>
              <Button type="button" onClick={close}>Cancel</Button>
              <Button variant="primary" type="submit" disabled={saving}>{saving ? 'Saving...' : 'Save'}</Button>
            </FormActions>
          </form>
        </Modal>
      )}
    </>
  )
}

// A connected source in a panel's List
interface SourceRowProps {
  title: string
  subtitle?: string
  /** Facts after the subtitle and last sync time. */
  meta?: React.ReactNode[]
  active: boolean
  lastSyncAt: string | null
  /** Feeds record attempts, not successes, so they say "Last checked". */
  lastSyncLabel?: string
  sync?: SyncStatus
  badges?: React.ReactNode
  onToggleActive?: () => void
  onEdit?: () => void
  onDelete?: () => void
  /** What deleting takes with it and what stays, shown in the confirmation. */
  deleteConsequence?: string
  onSync?: () => Promise<unknown>
  additionalActions?: React.ReactNode
  children?: React.ReactNode
}

export const SourceRow = ({
  title,
  subtitle,
  meta = [],
  active,
  lastSyncAt,
  lastSyncLabel = 'Last sync',
  sync,
  badges,
  onToggleActive,
  onEdit,
  onDelete,
  deleteConsequence,
  onSync,
  additionalActions,
  children,
}: SourceRowProps) => (
  <Row
    title={title}
    muted={!active}
    badges={<><StatusBadge active={active} />{sync && <SyncFailingBadge status={sync} />}{badges}</>}
    meta={[subtitle, `${lastSyncLabel}: ${formatRelativeTime(lastSyncAt)}`, ...meta]}
    actions={<>
      {onSync && <SyncButton onSync={onSync} disabled={!active} />}
      {onToggleActive && <PauseButton active={active} onClick={onToggleActive} />}
      {additionalActions}
      {onEdit && <Button size="sm" onClick={onEdit}>Edit</Button>}
      {onDelete && <ConfirmButton confirm={`Delete "${title}"?${deleteConsequence ? ` ${deleteConsequence}` : ''}`} onConfirm={onDelete} />}
    </>}
  >
    {sync && <SyncFailure status={sync} />}
    {children}
  </Row>
)

const capitalize = (value: string) => value.charAt(0).toUpperCase() + value.slice(1)

/** The sensitivities every source accepts. Email accounts also accept "hidden", passed as an extra option. */
export const SENSITIVITIES = ['public', 'basic', 'internal', 'confidential'] as const
export type Sensitivity = typeof SENSITIVITIES[number]

type SelectProps = Omit<ComponentProps<'select'>, 'value' | 'onChange'>
type AccessProject = { id: number; title: string; repo_path?: string | null }

/** Picks a source's project; `Field` wires its label. */
export const ProjectSelect = ({ value, projects, onChange, ...props }: SelectProps & {
  value: number | null | undefined
  projects: AccessProject[]
  onChange: (id: number | undefined) => void
}) => (
  <Select {...props} value={value || ''} onChange={e => onChange(e.target.value ? parseInt(e.target.value) : undefined)}>
    <option value="">No project</option>
    {/* A project the list doesn't hold (not visible to this user) still shows, rather than reading as "No project" */}
    {value && !projects.some(p => p.id === value) && <option value={value}>Project #{value}</option>}
    {projects.map(p => <option key={p.id} value={p.id}>{p.repo_path ? `${p.title} (${p.repo_path})` : p.title}</option>)}
  </Select>
)

/** Picks a source's sensitivity; `children` adds options beyond SENSITIVITIES. */
export const SensitivitySelect = <T extends string = Sensitivity>({ value, onChange, children, ...props }: SelectProps & {
  value: T
  onChange: (value: T) => void
}) => (
  <Select {...props} value={value} onChange={e => onChange(e.target.value as T)}>
    {SENSITIVITIES.map(v => <option key={v} value={v}>{capitalize(v)}</option>)}
    {children}
  </Select>
)

/** A panel's load error. Until the first load succeeds it replaces the panel; after that the list stays
 * on screen and the failure goes in `reloadError`, so a refetch after an action doesn't hide its row. */
export const useLoadError = () => {
  const loaded = useRef(false)
  const [error, setError] = useState<string | null>(null)
  const [reloadError, setReloadError] = useState<string | null>(null)
  const loadSucceeded = useCallback(() => {
    loaded.current = true
    setError(null)
    setReloadError(null)
  }, [])
  const loadFailed = useCallback((e: unknown, fallback: string) => {
    const message = e instanceof Error ? e.message : fallback
    if (loaded.current) setReloadError(message)
    else setError(message)
  }, [])
  return { error, reloadError, loadSucceeded, loadFailed }
}

/** Wraps an async action with a flag that is true while it runs, to disable the controls that started it. */
export const useBusy = <A extends unknown[], R>(action: (...args: A) => Promise<R>) => {
  const [busy, setBusy] = useState(false)
  // The action's result passes through: a `false` from useActionNotice's run is how a failed save says so.
  const run = async (...args: A): Promise<R> => {
    setBusy(true)
    try {
      return await action(...args)
    } finally {
      setBusy(false)
    }
  }
  return [busy, run] as const
}

/**
 * Inline project and sensitivity pickers for a row; "No project" sends project_id: null.
 * With `inheritedSensitivity`, a null sensitivity shows as "Inherit (<it>)", and picking that sends sensitivity: null.
 */
export const AccessSelects = <S extends Sensitivity | null = Sensitivity>({ projectId, sensitivity, inheritedSensitivity, projects, disabled, busy, onChange }: {
  projectId: number | null | undefined
  sensitivity: string | null
  inheritedSensitivity?: string
  projects: AccessProject[]
  disabled?: boolean
  /** A save is in flight: the selects stay usable, so a keyboard user's next step isn't dropped. */
  busy?: boolean
  onChange: (updates: { project_id?: number | null; sensitivity?: S }) => unknown
}) => {
  const teamsOn = useModule('teams')
  const project = useSettled(projectId ?? null, id => onChange({ project_id: id }))
  const level = useSettled(sensitivity ?? 'inherit', s => onChange({ sensitivity: (s === 'inherit' ? null : s) as S }))
  return (
  <>
    {teamsOn && (
      <ProjectSelect className="w-auto py-1 text-xs" value={project.draft} projects={projects} disabled={disabled} aria-busy={busy}
        title="Project" aria-label="Project" onBlur={project.flush} onChange={id => project.change(id ?? null)} />
    )}
    <SensitivitySelect<Sensitivity | 'inherit'> className="w-auto py-1 text-xs" value={level.draft as Sensitivity | 'inherit'}
      disabled={disabled} aria-busy={busy} title="Sensitivity" aria-label="Sensitivity" onBlur={level.flush}
      onChange={level.change}>
      {inheritedSensitivity !== undefined && <option value="inherit">Inherit ({capitalize(inheritedSensitivity)})</option>}
    </SensitivitySelect>
  </>
  )
}

interface FileButtonProps extends Pick<ComponentProps<typeof Button>, 'variant' | 'size'> {
  inputRef: RefObject<HTMLInputElement | null>
  label: string
  busy?: boolean
  accept: string
  multiple?: boolean
  onChange: (e: React.ChangeEvent<HTMLInputElement>) => void
}

/** A real button that opens a hidden file picker, so uploads work from the keyboard. */
export const FileButton = ({ inputRef, label, busy, accept, multiple, onChange, variant = 'primary', size }: FileButtonProps) => (
  <>
    <Button variant={variant} size={size} onClick={() => inputRef.current?.click()} disabled={busy}>
      {busy ? 'Uploading...' : label}
    </Button>
    <input ref={inputRef} type="file" accept={accept} multiple={multiple} onChange={onChange} className="hidden" tabIndex={-1} />
  </>
)

/** Loads the projects a source can be filed under: none while the teams module is off, or
 * when the caller may not list projects, so a missing `projects` scope never hides the panel. */
export const useSourceProjects = () => {
  const { listProjects } = useProjects()
  const teamsOn = useModule('teams')
  return useCallback(
    (): Promise<Project[]> => (teamsOn ? listProjects().catch(e => {
      if (e instanceof MCPError && e.denied) return []
      throw e
    }) : Promise.resolve([])),
    [teamsOn, listProjects],
  )
}

/** Project picker for an account form; absent while the teams module is off. */
export const ProjectField = ({ hint, ...props }: ComponentProps<typeof ProjectSelect> & { hint: string }) =>
  useModule('teams') ? <Field label="Project" hint={hint}><ProjectSelect {...props} /></Field> : null

/** Uploads each file in turn, carrying on past failures: how many went up, and each failure as "name (reason)". */
export const uploadEach = async (files: File[], upload: (file: File) => Promise<unknown>) => {
  let uploaded = 0
  const failures: string[] = []
  for (const file of files) {
    try {
      await upload(file)
      uploaded++
    } catch (e) {
      failures.push(`${file.name} (${e instanceof Error ? e.message : 'Upload failed'})`)
    }
  }
  return { uploaded, failed: failures.length ? `Not uploaded: ${failures.join('; ')}` : null }
}
