import React, { useState, useEffect, useCallback } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { getPollBySlug, submitPollResponse, getPollResults, getResponseByToken, updatePollResponse } from '../../hooks/usePolls'
import type { Poll, AvailabilitySlot, SlotAggregation, AvailabilityLevel } from '../../hooks/usePolls'
import PollGrid, { offersSlot, pollDailyWindow } from './PollGrid'
import { getUserTimezone, COMMON_TIMEZONES, formatTimezone } from '../../utils/timezones'
import { Button, ButtonLink, Card, Field, FieldRow, Input, Notice, Page, Select, ToggleGroup, useActionNotice, requiredLabel, copyText } from '@/components/shared/ui'

export const PollRespond: React.FC = () => {
  const { slug } = useParams<{ slug: string }>()
  const [searchParams] = useSearchParams()
  const editToken = searchParams.get('edit')

  const [poll, setPoll] = useState<Poll | null>(null)
  const [aggregation, setAggregation] = useState<SlotAggregation[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [respondentName, setRespondentName] = useState('')
  const [selectedSlots, setSelectedSlots] = useState<AvailabilitySlot[]>([])
  const [currentLevel, setCurrentLevel] = useState<AvailabilityLevel>(1)
  const [displayTimezone, setDisplayTimezone] = useState(getUserTimezone())
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [submitted, setSubmitted] = useState(false)
  const [responseEditToken, setResponseEditToken] = useState<string | null>(null)
  const [existingResponseId, setExistingResponseId] = useState<number | null>(null)
  const [isEditMode, setIsEditMode] = useState(false)
  const [droppedSlots, setDroppedSlots] = useState(0)
  const { run, notice } = useActionNotice()

  // Helper to get/set edit token from localStorage
  const getStoredToken = (pollSlug: string): string | null => {
    try {
      return localStorage.getItem(`poll_edit_token_${pollSlug}`)
    } catch {
      return null
    }
  }

  const storeToken = (pollSlug: string, token: string) => {
    try {
      localStorage.setItem(`poll_edit_token_${pollSlug}`, token)
    } catch {
      // localStorage not available, ignore
    }
  }

  // Load poll data
  useEffect(() => {
    if (!slug) return

    const loadPoll = async () => {
      setLoading(true)
      setError(null)
      try {
        const pollData = await getPollBySlug(slug)
        setPoll(pollData)

        // Load results which includes aggregation
        const results = await getPollResults(slug)
        setAggregation(results.aggregated || [])

        // Check for edit token: URL param first, then localStorage
        const tokenToUse = editToken || getStoredToken(slug)

        if (tokenToUse) {
          try {
            const existingResponse = await getResponseByToken(slug, tokenToUse)
            setExistingResponseId(existingResponse.response_id)
            setRespondentName(existingResponse.respondent_name || '')
            // Slots the owner has since removed can't be unticked in the grid and would fail the whole update.
            const offered = existingResponse.availabilities.filter(offersSlot(pollData))
            setSelectedSlots(offered)
            setDroppedSlots(existingResponse.availabilities.length - offered.length)
            setResponseEditToken(tokenToUse)
            setIsEditMode(true)
            // Ensure token is stored (in case it came from URL)
            storeToken(slug, tokenToUse)
          } catch {
            // Invalid token - clear it and allow new submission
            console.warn('Invalid edit token, ignoring')
            try {
              localStorage.removeItem(`poll_edit_token_${slug}`)
            } catch {
              // ignore
            }
          }
        }
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to load poll')
      } finally {
        setLoading(false)
      }
    }

    loadPoll()
  }, [slug, editToken])

  // Handle slot selection changes from grid
  const handleSlotsChange = useCallback((slots: AvailabilitySlot[]) => {
    setSelectedSlots(slots)
  }, [])

  // Submit or update response
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!slug || !poll) return

    setIsSubmitting(true)
    setError(null)

    try {
      if (isEditMode && existingResponseId && responseEditToken) {
        // Update existing response
        await updatePollResponse(slug, existingResponseId, responseEditToken, {
          respondent_name: respondentName.trim(),
          availabilities: selectedSlots,
        })
      } else {
        // Create new response
        const response = await submitPollResponse(slug, {
          respondent_name: respondentName.trim(),
          availabilities: selectedSlots,
        })
        // Later saves from this page update the response just created
        setExistingResponseId(response.response_id)
        setResponseEditToken(response.edit_token)
        setIsEditMode(true)
        // Store token so returning users auto-edit their response
        storeToken(slug, response.edit_token)
      }
      setSubmitted(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to submit response')
      return
    } finally {
      setIsSubmitting(false)
    }
    await refreshResults(slug)
  }

  // The response is saved by now, so a failed refresh only leaves the counts stale
  const refreshResults = async (pollSlug: string) => {
    try {
      const results = await getPollResults(pollSlug)
      setAggregation(results.aggregated || [])
    } catch {
      console.warn('Failed to refresh poll results')
    }
  }

  if (loading || !poll) {
    return <Page title="Availability poll" width="narrow" loading={loading && 'Loading poll...'} error={loading ? null : error ?? 'Poll not found'} />
  }

  if (poll.status !== 'open') {
    return (
      <Page title={poll.title} description={poll.description} width="narrow">
          <Notice tone="warning">
            <p className="mb-2">This poll is no longer accepting responses.</p>
            {poll.finalized_time && (
              <p>
                Meeting scheduled for:{' '}
                <strong>
                  {new Date(poll.finalized_time).toLocaleString('en-US', {
                    timeZone: displayTimezone,
                    dateStyle: 'full',
                    timeStyle: 'short',
                  })}
                </strong>
              </p>
            )}
          </Notice>
      </Page>
    )
  }

  if (submitted) {
    const editUrl = responseEditToken
      ? `${window.location.origin}/polls/respond/${slug}?edit=${responseEditToken}`
      : null

    return (
      <Page title={poll.title} width="narrow">
          <Notice tone="success">
            <h2 className="font-semibold">Response submitted</h2>
            <p>Your availability has been recorded.</p>
          </Notice>
          {notice}
          <Card>
            {editUrl && (
              <div className="mb-4">
                <p className="text-sm text-slate-600 mb-2">Save this link to edit your response later:</p>
                <div className="flex gap-2">
                  <Input
                    type="text"
                    readOnly
                    value={editUrl}
                    aria-label="Edit link"
                    onClick={(e) => (e.target as HTMLInputElement).select()}
                    className="flex-1 bg-slate-50"
                  />
                  <Button
                    type="button"
                    onClick={() => run(() => copyText(editUrl), 'Link copied')}
                  >
                    Copy
                  </Button>
                </div>
              </div>
            )}
            <div className="flex flex-wrap gap-3">
              <Button variant="primary"
                type="button"
                onClick={() => setSubmitted(false)}
              >
                Edit response
              </Button>
              <ButtonLink to={`/polls/results/${slug}`}>View results</ButtonLink>
            </div>
          </Card>
      </Page>
    )
  }

  return (
    <Page title={poll.title} description={poll.description} width="narrow">
        <form onSubmit={handleSubmit} className="space-y-6">
          {/* Name and Timezone */}
          <Card>
            <FieldRow>
              <Field label={requiredLabel('Your name')}>
                <Input
                  type="text"
                  id="respondentName"
                  value={respondentName}
                  onChange={(e) => setRespondentName(e.target.value)}
                  placeholder="Enter your name"
                  required
                />
              </Field>

              <Field label="Your timezone">
                <Select
                  id="displayTimezone"
                  value={displayTimezone}
                  onChange={(e) => setDisplayTimezone(e.target.value)}
                >
                  {!COMMON_TIMEZONES.includes(displayTimezone) && (
                    <option value={displayTimezone}>{formatTimezone(displayTimezone)}</option>
                  )}
                  {COMMON_TIMEZONES.map(tz => (
                    <option key={tz} value={tz}>{formatTimezone(tz)}</option>
                  ))}
                </Select>
              </Field>
            </FieldRow>
          </Card>

          {/* Availability Level Selector */}
          <Card title="Availability level" description="Click and drag on the grid, or use the arrow keys and Space, to mark your availability">
            <ToggleGroup label="Availability level" value={String(currentLevel)} onChange={v => setCurrentLevel(Number(v) as typeof currentLevel)}
              options={[{ value: '1', label: 'Available' }, { value: '2', label: 'If needed' }]} />
          </Card>

          {droppedSlots > 0 && (
            <Notice tone="warning">
              {droppedSlots === 1
                ? '1 of your earlier answers is for a time this poll no longer offers. It will be removed when you save.'
                : `${droppedSlots} of your earlier answers are for times this poll no longer offers. They will be removed when you save.`}
            </Notice>
          )}

          {/* Grid */}
          <Card className="overflow-x-auto">
            <PollGrid
              datetimeStart={new Date(poll.datetime_start)}
              datetimeEnd={new Date(poll.datetime_end)}
              slotDurationMinutes={poll.slot_duration_minutes}
              dailyWindow={pollDailyWindow(poll)}
              displayTimezone={displayTimezone}
              selectedSlots={selectedSlots}
              onSlotsChange={handleSlotsChange}
              availabilityLevel={currentLevel}
            />
          </Card>

          {/* Submit */}
          <div className="flex flex-col items-center gap-3">
            {error && <Notice tone="error">{error}</Notice>}
            <Button variant="primary"
              type="submit"
              disabled={isSubmitting || !respondentName.trim()}
            >
              {isSubmitting ? 'Submitting...' : isEditMode ? 'Update availability' : 'Submit availability'}
            </Button>
          </div>
        </form>

        {/* Current Results Link */}
        {aggregation.length > 0 && (
          <div className="text-center">
            <p className="text-slate-600">
              {poll.response_count} {poll.response_count === 1 ? 'response' : 'responses'} so far.{' '}
              <Link to={`/polls/results/${slug}`} className="text-primary hover:underline">
                View full results
              </Link>
            </p>
          </div>
        )}
    </Page>
  )
}

export default PollRespond
