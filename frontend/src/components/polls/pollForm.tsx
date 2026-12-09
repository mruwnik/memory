import React from 'react'
import { COMMON_TIMEZONES, formatHour, formatTimezone } from '../../utils/timezones'
import { Button, Card, Field, FieldRow, Input, Notice, Select, Textarea, requiredLabel } from '@/components/shared/ui'

// Mirrors MAX_POLL_SLOTS in api/polls.py: a respondent available throughout sends every slot in one response.
export const MAX_POLL_SLOTS = 200

const DAY_MS = 24 * 60 * 60 * 1000

/** The grid runs from the start hour to the end hour on each day, so both ranges must be non-empty. */
export const rangeErrors = ({ date_start, date_end, time_start, time_end, slot_duration }: {
  date_start: string
  date_end: string
  time_start: number
  time_end: number
  slot_duration: number
}) => {
  const days = date_start && date_end ? Math.round((Date.parse(date_end) - Date.parse(date_start)) / DAY_MS) + 1 : 0
  const slots = days * Math.max(time_end - time_start, 0) * (60 / slot_duration)
  return {
    date: date_start && date_end && date_end < date_start ? 'End date must be on or after the start date' : null,
    hour: time_end <= time_start ? 'End hour must be after the start hour' : null,
    slots: slots > MAX_POLL_SLOTS
      ? `That makes ${slots} time slots; a poll can offer at most ${MAX_POLL_SLOTS}. Use longer slots or fewer days or hours.`
      : null,
  }
}

export interface PollFormValues {
  title: string
  description: string
  timezone: string
  date_start: string
  date_end: string
  time_start: number
  time_end: number
  slot_duration: 15 | 30 | 60
}

const NUMERIC_FIELDS = new Set(['time_start', 'time_end', 'slot_duration'])

interface PollFormProps<V extends PollFormValues> {
  values: V
  setValues: (update: (prev: V) => V) => void
  onSubmit: () => void
  onCancel: () => void
  submitting: boolean
  submitLabel: string
  submittingLabel: string
  error: string | null
  /** Fields shown after the description, e.g. the edit form's status. */
  children?: React.ReactNode
  /** A poll with responses keeps its slot duration: their slots would no longer line up. */
  slotsLocked?: boolean
  /** Like the server, check the dates, hours and slot count only when they change, so an older, larger poll can still be renamed or closed. */
  gridChanged?: boolean
}

const NO_ERRORS = { date: null, hour: null, slots: null }

/** The fields, validation and buttons that creating and editing a poll share. */
export function PollForm<V extends PollFormValues>({
  values, setValues, onSubmit, onCancel, submitting, submitLabel, submittingLabel, error, children, slotsLocked = false, gridChanged = true,
}: PollFormProps<V>) {
  const errors = gridChanged ? rangeErrors(values) : NO_ERRORS
  const handleChange = (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => {
    const { name, value } = e.target
    setValues(prev => ({ ...prev, [name]: NUMERIC_FIELDS.has(name) ? parseInt(value, 10) : value }))
  }
  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    onSubmit()
  }

  return (
    <Card>
      <form className="space-y-4" onSubmit={handleSubmit}>
        {error && <Notice tone="error">{error}</Notice>}

        <Field label={requiredLabel('Poll title')}>
          <Input
            type="text"
            id="title"
            name="title"
            value={values.title}
            onChange={handleChange}
            placeholder="e.g., Team Planning Meeting"
            required
          />
        </Field>

        <Field label="Description">
          <Textarea
            id="description"
            name="description"
            value={values.description}
            onChange={handleChange}
            placeholder="Optional description or agenda"
            rows={3}
          />
        </Field>

        {children}

        <FieldRow>
          <Field label={requiredLabel('Start date')}>
            <Input type="date" id="date_start" name="date_start" value={values.date_start} onChange={handleChange} required />
          </Field>

          <Field label={requiredLabel('End date')} error={errors.date}>
            <Input type="date" id="date_end" name="date_end" value={values.date_end} onChange={handleChange} required />
          </Field>
        </FieldRow>

        <FieldRow>
          <Field label="Start hour">
            <Select id="time_start" name="time_start" value={values.time_start} onChange={handleChange}>
              {Array.from({ length: 24 }, (_, i) => (
                <option key={i} value={i}>{formatHour(i)}</option>
              ))}
            </Select>
          </Field>

          <Field label="End hour" error={errors.hour}>
            <Select id="time_end" name="time_end" value={values.time_end} onChange={handleChange}>
              {Array.from({ length: 24 }, (_, i) => (
                <option key={i + 1} value={i + 1}>{formatHour(i + 1)}</option>
              ))}
            </Select>
          </Field>
        </FieldRow>

        <FieldRow>
          <Field
            label="Time slot duration"
            hint={slotsLocked && 'Cannot change slot duration when responses exist'}
            error={errors.slots}
          >
            <Select
              id="slot_duration"
              name="slot_duration"
              value={values.slot_duration}
              onChange={handleChange}
              disabled={slotsLocked}
              className="disabled:bg-slate-50"
            >
              <option value={15}>15 minutes</option>
              <option value={30}>30 minutes</option>
              <option value={60}>1 hour</option>
            </Select>
          </Field>

          <Field label="Timezone">
            <Select id="timezone" name="timezone" value={values.timezone} onChange={handleChange}>
              {!COMMON_TIMEZONES.includes(values.timezone) && (
                <option value={values.timezone}>{formatTimezone(values.timezone)}</option>
              )}
              {COMMON_TIMEZONES.map(tz => (
                <option key={tz} value={tz}>{formatTimezone(tz)}</option>
              ))}
            </Select>
          </Field>
        </FieldRow>

        <p className="text-sm text-slate-500 mb-6">
          Each day offers the start to end hour in this timezone. Respondents see the times in their own timezone.
        </p>

        <div className="flex justify-end gap-3">
          <Button type="button" onClick={onCancel}>Cancel</Button>
          <Button
            variant="primary"
            type="submit"
            disabled={submitting || !values.title || !!errors.date || !!errors.hour || !!errors.slots}
          >
            {submitting ? submittingLabel : submitLabel}
          </Button>
        </div>
      </form>
    </Card>
  )
}
