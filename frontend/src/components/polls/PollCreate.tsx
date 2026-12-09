import React, { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { usePolls } from '../../hooks/usePolls'
import { getBrowserTimezone, toUTCDatetime } from '../../utils/timezones'
import { localDate } from '../../utils/format'
import { PollForm, type PollFormValues } from './pollForm'
import { Page } from '@/components/shared/ui'

function daysFromNow(days: number): string {
  const date = new Date()
  date.setDate(date.getDate() + days)
  return localDate(date)
}

export const PollCreate: React.FC = () => {
  const navigate = useNavigate()
  const { createPoll } = usePolls()

  const [formData, setFormData] = useState<PollFormValues>(() => ({
    title: '',
    description: '',
    timezone: getBrowserTimezone(),
    date_start: daysFromNow(1),
    date_end: daysFromNow(8),
    time_start: 9,
    time_end: 17,
    slot_duration: 30,
  }))
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const handleSubmit = async () => {
    setError(null)
    setIsSubmitting(true)
    try {
      const poll = await createPoll({
        title: formData.title,
        description: formData.description || undefined,
        datetime_start: toUTCDatetime(formData.date_start, formData.time_start, formData.timezone),
        datetime_end: toUTCDatetime(formData.date_end, formData.time_end, formData.timezone),
        slot_duration: formData.slot_duration,
        window_timezone: formData.timezone,
        window_start_hour: formData.time_start,
        window_end_hour: formData.time_end,
      })
      navigate(`/polls/results/${poll.slug}`)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create poll')
    } finally {
      setIsSubmitting(false)
    }
  }

  return (
    <Page back={{ to: '/polls', label: 'Polls' }} title="New poll" width="narrow">
      <PollForm
        values={formData}
        setValues={setFormData}
        onSubmit={handleSubmit}
        onCancel={() => navigate('/polls')}
        submitting={isSubmitting}
        submitLabel="Create poll"
        submittingLabel="Creating..."
        error={error}
      />
    </Page>
  )
}

export default PollCreate
