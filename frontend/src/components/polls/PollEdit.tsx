import React, { useState, useEffect } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { usePolls, getPollBySlug } from '../../hooks/usePolls'
import type { Poll, PollStatus } from '../../hooks/usePolls'
import { getBrowserTimezone, toUTCDatetime, fromUTCToLocal } from '../../utils/timezones'
import { PollForm, type PollFormValues } from './pollForm'
import { Field, Page, Select } from '@/components/shared/ui'

const STATUS_LABELS: Record<PollStatus, string> = { open: 'Open', closed: 'Closed', finalized: 'Finalized', cancelled: 'Cancelled' }
const STATUS_HINTS: Record<PollStatus, string> = {
  open: 'Respondents can submit their availability',
  closed: 'No new responses allowed, but not finalized yet',
  finalized: 'Poll is complete with a scheduled time',
  cancelled: 'Poll was cancelled and accepts no responses',
}

interface FormData extends PollFormValues {
  status: PollStatus
}

const WINDOW_FIELDS = ['date_start', 'date_end', 'time_start', 'time_end', 'timezone'] as const

export const PollEdit: React.FC = () => {
  const { slug } = useParams<{ slug: string }>()
  const navigate = useNavigate()
  const { updatePoll } = usePolls()

  const [poll, setPoll] = useState<Poll | null>(null)
  const [loading, setLoading] = useState(true)
  const [formData, setFormData] = useState<FormData | null>(null)
  const [loadedForm, setLoadedForm] = useState<FormData | null>(null)
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // Load existing poll data
  useEffect(() => {
    if (!slug) return

    const loadPoll = async () => {
      setLoading(true)
      setError(null)
      try {
        const pollData = await getPollBySlug(slug)
        setPoll(pollData)

        // Convert UTC datetimes to local form values
        const timezone = pollData.window_timezone ?? getBrowserTimezone()
        const start = fromUTCToLocal(pollData.datetime_start, timezone)
        const end = fromUTCToLocal(pollData.datetime_end, timezone)

        const loaded: FormData = {
          title: pollData.title,
          description: pollData.description || '',
          status: pollData.status,
          timezone,
          date_start: start.date,
          date_end: end.date,
          time_start: pollData.window_start_hour ?? start.hour,
          time_end: pollData.window_end_hour ?? (end.hour === 0 ? 24 : end.hour),
          slot_duration: pollData.slot_duration_minutes as 15 | 30 | 60,
        }
        setFormData(loaded)
        setLoadedForm(loaded)
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to load poll')
      } finally {
        setLoading(false)
      }
    }

    loadPoll()
  }, [slug])

  const windowChanged = WINDOW_FIELDS.some(field => formData?.[field] !== loadedForm?.[field])
  const slotsChanged = formData?.slot_duration !== loadedForm?.slot_duration

  const handleSubmit = async () => {
    if (!formData || !poll) return

    setError(null)
    setIsSubmitting(true)

    try {
      // Only a change: the stored window may not round-trip through the form
      // (one made through the MCP tool, or in another zone), and a title fix must not move it.
      // A poll without a daily window shows its start and end hours, so resending them would impose one.
      const window = windowChanged ? {
        datetime_start: toUTCDatetime(formData.date_start, formData.time_start, formData.timezone),
        datetime_end: toUTCDatetime(formData.date_end, formData.time_end, formData.timezone),
        window_timezone: formData.timezone,
        window_start_hour: formData.time_start,
        window_end_hour: formData.time_end,
      } : {}

      await updatePoll({
        poll_id: poll.id,
        title: formData.title,
        // Left out means "unchanged" to the tool, so an emptied box must send "".
        description: formData.description,
        // Only a change, so saving an edit never refinalizes a finalized poll.
        status: formData.status === poll.status ? undefined : formData.status,
        ...window,
        // The server rechecks the grid whenever a slot duration is sent.
        slot_duration: slotsChanged ? formData.slot_duration : undefined,
      })
      navigate(`/polls/results/${slug}`)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update poll')
    } finally {
      setIsSubmitting(false)
    }
  }

  const back = { to: '/polls', label: 'Polls' }
  if (loading || !formData || !poll) {
    return <Page back={back} title="Edit poll" width="narrow" loading={loading && 'Loading poll...'} error={loading ? null : error ?? 'Poll not found'} />
  }
  const setValues = (update: (prev: FormData) => FormData) => setFormData(prev => prev && update(prev))

  return (
    <Page back={back} title="Edit poll" width="narrow">
      <PollForm
        values={formData}
        setValues={setValues}
        onSubmit={handleSubmit}
        onCancel={() => navigate(`/polls/results/${slug}`)}
        submitting={isSubmitting}
        submitLabel="Save changes"
        submittingLabel="Saving..."
        error={error}
        slotsLocked={poll.response_count > 0}
        gridChanged={windowChanged || slotsChanged}
      >
        <Field label="Status" hint={STATUS_HINTS[formData.status]}>
          <Select
            id="status"
            name="status"
            value={formData.status}
            onChange={e => setValues(prev => ({ ...prev, status: e.target.value as PollStatus }))}
          >
            <option value="open">Open</option>
            <option value="closed">Closed</option>
            {/* Finalizing needs a meeting time, so it happens on the results page; keep a finalized or cancelled poll's status selectable as-is. */}
            {formData.status !== 'open' && formData.status !== 'closed' && <option value={formData.status}>{STATUS_LABELS[formData.status]}</option>}
          </Select>
        </Field>
      </PollForm>
    </Page>
  )
}

export default PollEdit
