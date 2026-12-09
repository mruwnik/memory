import { useCallback, useEffect, useState } from 'react'
import { useAuth } from '@/hooks/useAuth'
import { DEADLINE_LIMIT, useDeadlines, type Deadline, type DeadlineAttachment, type DeadlineForm } from '@/hooks/useDeadlines'
import { useNewestRequest } from '@/hooks/useNewestRequest'
import type { TaskPriority } from '@/hooks/useTasks'
import { PRIORITY_TONES } from '@/constants/priority'
import { getUserTimezone } from '@/utils/timezones'
import {
  Badge, Button, Checkbox, ConfirmButton, EmptyState, ExpandToggle, Field, FieldRow, FormActions, Input, List, LoadingState,
  Modal, MultiSelect, Notice, Page, Row, Select, SubList, Textarea, ToggleGroup, Toolbar, requiredLabel, useActionNotice,
} from '@/components/shared/ui'

type Range = '14' | '90' | '365'

const RANGES: { value: Range; label: string }[] = [
  { value: '14', label: 'Next 2 weeks' },
  { value: '90', label: 'Next 3 months' },
  { value: '365', label: 'Next year' },
]

const emptyForm: DeadlineForm = { title: '', date: '', priority: '', description: '', tags: [] }

const toForm = (d: Deadline): DeadlineForm => ({
  title: d.title, date: d.date, priority: d.priority ?? '', description: d.description ?? '', tags: d.tags,
})

const localDay = (date: string) => {
  const [y, m, d] = date.split('-').map(Number)
  return new Date(y, m - 1, d)
}

const utcDay = ([y, m, d]: number[]) => Date.UTC(y, m - 1, d)

/** Days from today to `date`, where today is on the user's timezone, as the server counts it. */
const daysUntil = (date: string) => {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: getUserTimezone(), year: 'numeric', month: 'numeric', day: 'numeric' })
    .formatToParts(new Date())
  const today = ['year', 'month', 'day'].map(type => Number(parts.find(p => p.type === type)!.value))
  return (utcDay(date.split('-').map(Number)) - utcDay(today)) / 86400000
}

const dueBadge = (date: string) => {
  const days = daysUntil(date)
  if (days < 0) return <Badge tone="danger">Overdue</Badge>
  if (days === 0) return <Badge tone="warning">Today</Badge>
  if (days === 1) return <Badge tone="info">Tomorrow</Badge>
  return null
}

const longDate = (date: string) => localDay(date).toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' })

const DeadlineModal = ({ deadline, onSave, onClose }: {
  deadline: Deadline | null
  onSave: (form: DeadlineForm) => Promise<unknown>
  onClose: () => void
}) => {
  const [form, setForm] = useState(deadline ? toForm(deadline) : emptyForm)
  const [saving, setSaving] = useState(false)
  const { run, notice } = useActionNotice()
  const set = (change: Partial<DeadlineForm>) => setForm(f => ({ ...f, ...change }))

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    setSaving(true)
    await run(() => onSave({ ...form, title: form.title.trim(), description: form.description.trim() }))
    setSaving(false)
  }

  return (
    <Modal title={deadline ? 'Edit deadline' : 'New deadline'} onClose={onClose} size="md">
      <form onSubmit={submit} className="space-y-4">
        {notice}
        <Field label={requiredLabel('Title')}>
          <Input value={form.title} onChange={e => set({ title: e.target.value })} required autoFocus />
        </Field>
        <FieldRow>
          <Field label={requiredLabel('Date')}>
            <Input type="date" value={form.date} onChange={e => set({ date: e.target.value })} required />
          </Field>
          <Field label="Priority">
            <Select value={form.priority} onChange={e => set({ priority: e.target.value as TaskPriority | '' })}>
              <option value="">No priority</option>
              <option value="low">Low</option>
              <option value="medium">Medium</option>
              <option value="high">High</option>
              <option value="urgent">Urgent</option>
            </Select>
          </Field>
        </FieldRow>
        <Field label="Description">
          <Textarea rows={3} value={form.description} onChange={e => set({ description: e.target.value })} />
        </Field>
        <Field label="Tags">
          <MultiSelect options={form.tags} value={form.tags} onChange={tags => set({ tags })} creatable placeholder="Add a tag" />
        </Field>
        <FormActions>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" type="submit" disabled={saving || !form.title.trim() || !form.date}>
            {saving ? 'Saving...' : deadline ? 'Save' : 'Create'}
          </Button>
        </FormActions>
      </form>
    </Modal>
  )
}

const Attachments = ({ deadline, canWrite, onDetached }: { deadline: Deadline; canWrite: boolean; onDetached: () => void }) => {
  const { getAttachments, detachItem } = useDeadlines()
  const [expanded, setExpanded] = useState(false)
  const [items, setItems] = useState<DeadlineAttachment[] | null>(null)
  const { run, notice } = useActionNotice()
  const count = deadline.attachment_ids.length

  const toggle = () => {
    setExpanded(!expanded)
    if (!expanded && items === null) run(async () => setItems(await getAttachments(deadline.id)))
  }

  const detach = (item: DeadlineAttachment) => run(async () => {
    await detachItem(deadline.id, item.id)
    setItems(prev => prev?.filter(i => i.id !== item.id) ?? null)
    onDetached()
  })

  return (
    <SubList
      title={<ExpandToggle expanded={expanded} onClick={toggle}>{count} attached item{count === 1 ? '' : 's'}</ExpandToggle>}
      empty={expanded && items?.length === 0 && 'None you can open'}
      footer={notice}
    >
      {expanded && items === null && <li><LoadingState message="Loading items..." /></li>}
      {expanded && items?.map(item => (
        <Row key={item.id} compact title={item.title || `Item ${item.id}`} badges={<Badge>{item.modality}</Badge>}
          actions={canWrite && <ConfirmButton variant="secondary" confirm={`Detach "${item.title || `Item ${item.id}`}"? The item itself is kept.`}
            onConfirm={() => detach(item)}>Detach</ConfirmButton>} />
      ))}
    </SubList>
  )
}

const Deadlines = () => {
  const { listDeadlines, createDeadline, updateDeadline, deleteDeadline } = useDeadlines()
  const { hasScope } = useAuth()
  const canWrite = hasScope('organizer:write')
  const [deadlines, setDeadlines] = useState<Deadline[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [range, setRange] = useState<Range>('90')
  const [includePast, setIncludePast] = useState(false)
  const [editing, setEditing] = useState<Deadline | 'new' | null>(null)
  const { run, notice } = useActionNotice({ floating: true })
  const beginLoad = useNewestRequest()

  const load = useCallback(async () => {
    const isStale = beginLoad()
    try {
      const data = await listDeadlines({ days: Number(range), includePast })
      if (isStale()) return
      setDeadlines(data)
      setError(null)
    } catch (e) {
      if (!isStale()) setError(e instanceof Error ? e.message : 'Failed to load deadlines')
    }
  }, [listDeadlines, range, includePast, beginLoad])

  useEffect(() => { load() }, [load])

  // Widen the view to the saved date, so a deadline doesn't seem to vanish on save.
  const save = async (form: DeadlineForm) => {
    await (editing === 'new' || editing === null ? createDeadline(form) : updateDeadline(editing, form))
    setEditing(null)
    const days = daysUntil(form.date)
    if (days < 0) setIncludePast(true)
    const covering = RANGES.find(r => days <= Number(r.value))
    if (covering && Number(covering.value) > Number(range)) setRange(covering.value)
    if (!covering) run(async () => {}, `Saved "${form.title}". It is more than a year away, so it isn't listed yet.`)
    load()
  }

  const remove = (d: Deadline) => run(async () => {
    await deleteDeadline(d.id)
    setDeadlines(prev => prev?.filter(x => x.id !== d.id) ?? null)
  })

  const rangeLabel = RANGES.find(r => r.value === range)!.label.toLowerCase()

  return (
    <Page
      title="Deadlines"
      description={deadlines && `${deadlines.length} in the ${rangeLabel}${includePast ? ', with past ones' : ''}`}
      actions={canWrite && <Button variant="primary" onClick={() => setEditing('new')}>New deadline</Button>}
      loading={deadlines === null && !error && 'Loading deadlines...'}
      error={error}
      onRetry={load}
    >
      <Toolbar>
        <ToggleGroup label="Range" options={RANGES} value={range} onChange={setRange} />
        <Checkbox label="Include past" checked={includePast} onChange={e => setIncludePast(e.target.checked)} />
      </Toolbar>
      {notice}
      {deadlines?.length === DEADLINE_LIMIT && (
        <Notice tone="warning">Only the first {DEADLINE_LIMIT} are shown. Pick a shorter range{includePast && ' or leave out past ones'} to see the rest.</Notice>
      )}
      {deadlines?.length === 0
        ? <EmptyState message={`No deadlines in the ${rangeLabel}`} />
        : (
          <List>
            {deadlines?.map(d => (
              <Row
                key={d.id}
                title={d.title}
                badges={<>
                  {d.priority && <Badge tone={PRIORITY_TONES[d.priority]}>{d.priority}</Badge>}
                  {dueBadge(d.date)}
                  {d.tags.map(t => <Badge key={t}>{t}</Badge>)}
                </>}
                meta={[longDate(d.date)]}
                actions={canWrite && d.editable && <>
                  <Button size="sm" onClick={() => setEditing(d)}>Edit</Button>
                  <ConfirmButton confirm={`Delete "${d.title}"? Attached items are kept.`} onConfirm={() => remove(d)} />
                </>}
              >
                {d.description && <p className="text-slate-600 whitespace-pre-wrap">{d.description}</p>}
                {d.attachment_ids.length > 0 && <Attachments deadline={d} canWrite={canWrite && d.editable} onDetached={load} />}
              </Row>
            ))}
          </List>
        )}
      {editing && <DeadlineModal deadline={editing === 'new' ? null : editing} onSave={save} onClose={() => setEditing(null)} />}
    </Page>
  )
}

export default Deadlines
