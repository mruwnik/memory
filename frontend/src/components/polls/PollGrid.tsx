import React, { useState, useCallback, useMemo, useRef, useEffect } from 'react'
import type { AvailabilitySlot, AvailabilityLevel, Poll, SlotAggregation } from '../../hooks/usePolls'
import { getTimeKey, getDateKey, formatDateInTimezone } from '../../utils/timezones'

interface TimeSlot {
  start: Date
  end: Date
  key: string
}

export interface DailyWindow {
  timezone: string
  startHour: number
  endHour: number  // 24 = midnight at the end of the day
}

interface PollGridProps {
  datetimeStart: Date  // UTC datetime
  datetimeEnd: Date    // UTC datetime
  slotDurationMinutes: number
  dailyWindow?: DailyWindow | null
  displayTimezone: string  // For display only
  // Selection mode
  selectedSlots: AvailabilitySlot[]
  onSlotsChange?: (slots: AvailabilitySlot[]) => void
  // Heatmap mode (view results)
  aggregatedData?: SlotAggregation[]
  totalResponses?: number
  // Display options
  readonly?: boolean
  showLegend?: boolean
  availabilityLevel?: AvailabilityLevel // Current level being painted
}

interface GridData {
  slots: (TimeSlot | null)[][]  // [day][timeSlotIndex], null if no slot at that time
  timeKeys: string[]             // sorted time keys for labels
  dateKeys: string[]             // sorted date keys for headers
}

export const pollDailyWindow = (poll: Poll): DailyWindow | null =>
  poll.window_timezone !== null && poll.window_start_hour !== null && poll.window_end_hour !== null
    ? { timezone: poll.window_timezone, startHour: poll.window_start_hour, endHour: poll.window_end_hour }
    : null

// Mirrors the server's in_daily_window: the slot must start and end within the window's hours of one local day.
function dailyWindowFilter(daily: DailyWindow): (start: Date, end: Date) => boolean {
  const format = new Intl.DateTimeFormat('en-CA', {
    timeZone: daily.timezone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  })
  const local = (date: Date) => {
    const parts = Object.fromEntries(format.formatToParts(date).map(p => [p.type, p.value]))
    return { day: `${parts.year}-${parts.month}-${parts.day}`, minutes: Number(parts.hour) * 60 + Number(parts.minute) }
  }
  const nextDay = (day: string) => new Date(Date.parse(`${day}T00:00:00Z`) + 86_400_000).toISOString().slice(0, 10)
  return (start, end) => {
    const s = local(start)
    const e = local(end)
    if (s.minutes < daily.startHour * 60) return false
    if (e.day === s.day) return e.minutes <= daily.endHour * 60
    return daily.endHour === 24 && e.day === nextDay(s.day) && e.minutes === 0
  }
}

/** Whether the poll still offers this slot: the server refuses a response holding any other. */
export function offersSlot(poll: Poll): (slot: AvailabilitySlot) => boolean {
  const pollStart = Date.parse(poll.datetime_start)
  const pollEnd = Date.parse(poll.datetime_end)
  const slotMs = poll.slot_duration_minutes * 60 * 1000
  const daily = pollDailyWindow(poll)
  const inWindow = daily ? dailyWindowFilter(daily) : () => true
  return slot => {
    const start = Date.parse(slot.slot_start)
    const end = Date.parse(slot.slot_end)
    return end - start === slotMs
      && (start - pollStart) % slotMs === 0
      && start >= pollStart && end <= pollEnd
      && inWindow(new Date(start), new Date(end))
  }
}

// Generate all time slots for the grid based on UTC datetime range
// Returns slots organized as [day][timeSlotIndex] where each row represents
// the same time-of-day across all days. Cells are null where no slot exists.
function generateTimeSlots(
  datetimeStart: Date,
  datetimeEnd: Date,
  slotDurationMinutes: number,
  displayTimezone: string,
  dailyWindow?: DailyWindow | null,
): GridData {
  const slotMs = slotDurationMinutes * 60 * 1000
  const inWindow = dailyWindow ? dailyWindowFilter(dailyWindow) : () => true

  // First pass: collect all slots grouped by date
  const dayMap = new Map<string, Map<string, TimeSlot>>() // date -> timeKey -> slot
  const allTimeKeys = new Set<string>()

  let currentTime = new Date(datetimeStart)
  while (currentTime < datetimeEnd) {
    const slotEnd = new Date(currentTime.getTime() + slotMs)

    // Don't create partial slots that go past the end
    if (slotEnd > datetimeEnd) break
    if (!inWindow(currentTime, slotEnd)) {
      currentTime = slotEnd
      continue
    }

    const dateKey = getDateKey(currentTime, displayTimezone)
    const timeKey = getTimeKey(currentTime, displayTimezone)

    if (!dayMap.has(dateKey)) {
      dayMap.set(dateKey, new Map())
    }

    dayMap.get(dateKey)!.set(timeKey, {
      start: new Date(currentTime),
      end: slotEnd,
      key: currentTime.toISOString(),
    })

    allTimeKeys.add(timeKey)
    currentTime = slotEnd
  }

  // Sort dates chronologically
  const sortedDates = Array.from(dayMap.keys()).sort((a, b) => {
    return new Date(a).getTime() - new Date(b).getTime()
  })

  // Sort time keys chronologically
  const sortedTimeKeys = Array.from(allTimeKeys).sort()

  // Build the grid: for each day, create array with slots at their correct positions
  // Use null for times where that day doesn't have a slot
  const slots: (TimeSlot | null)[][] = []

  for (const dateKey of sortedDates) {
    const daySlots: (TimeSlot | null)[] = []
    const dayTimeMap = dayMap.get(dateKey)!

    for (const timeKey of sortedTimeKeys) {
      const slot = dayTimeMap.get(timeKey)
      daySlots.push(slot || null)
    }

    slots.push(daySlots)
  }

  return { slots, timeKeys: sortedTimeKeys, dateKeys: sortedDates }
}

// First cell with a slot stepping from [day, row] (inclusive) by [dDay, dRow], or null past the edge
function findSlotCell(
  slots: (TimeSlot | null)[][],
  [day, row]: [number, number],
  [dDay, dRow]: [number, number],
): [number, number] | null {
  for (; day >= 0 && day < slots.length && row >= 0 && row < (slots[day]?.length ?? 0); day += dDay, row += dRow) {
    if (slots[day][row]) return [day, row]
  }
  return null
}

// Get heatmap color based on availability
function getHeatmapColor(available: number, ifNeeded: number, maxResponses: number): string {
  if (maxResponses === 0) return '#f1f5f9' // slate-100

  const ratio = available / maxResponses
  const ifNeededRatio = ifNeeded / maxResponses

  if (available === maxResponses) {
    return '#22c55e' // green-500 - everyone available
  } else if (available > 0) {
    // Gradient from light to dark green based on ratio
    const lightness = 90 - (ratio * 40)
    return `hsl(142, 76%, ${lightness}%)`
  } else if (ifNeeded > 0) {
    // Yellow for "if needed" only
    const lightness = 90 - (ifNeededRatio * 30)
    return `hsl(48, 96%, ${lightness}%)`
  }

  return '#f1f5f9' // slate-100
}

// Format time key into 12h label
function formatTimeLabel(timeKey: string): string {
  const [hours, minutes] = timeKey.split(':').map(Number)
  const h = hours % 12 || 12
  const ampm = hours < 12 ? 'AM' : 'PM'
  return `${h}:${minutes.toString().padStart(2, '0')} ${ampm}`
}

export const PollGrid: React.FC<PollGridProps> = ({
  datetimeStart,
  datetimeEnd,
  slotDurationMinutes,
  dailyWindow,
  displayTimezone,
  selectedSlots,
  onSlotsChange,
  aggregatedData,
  totalResponses = 0,
  readonly = false,
  showLegend = true,
  availabilityLevel = 1,
}) => {
  const [isDragging, setIsDragging] = useState(false)
  const [dragMode, setDragMode] = useState<'select' | 'deselect'>('select')
  // Roving tabIndex: track which [dayIndex, rowIndex] cell is keyboard-focusable
  const [activeCell, setActiveCell] = useState<[number, number]>([0, 0])
  const gridRef = useRef<HTMLDivElement>(null)

  // Generate time slots grid
  // Keyed on the window's fields so callers can pass a fresh object each render
  const { timezone: windowZone, startHour, endHour } = dailyWindow ?? {}
  const gridData = useMemo(() => {
    const daily = windowZone !== undefined && startHour !== undefined && endHour !== undefined
      ? { timezone: windowZone, startHour, endHour }
      : null
    return generateTimeSlots(datetimeStart, datetimeEnd, slotDurationMinutes, displayTimezone, daily)
  }, [datetimeStart, datetimeEnd, slotDurationMinutes, displayTimezone, windowZone, startHour, endHour])

  // Create a map of selected slots for O(1) lookup
  const selectedMap = useMemo(() => {
    const map = new Map<string, AvailabilitySlot>()
    for (const slot of selectedSlots) {
      map.set(new Date(slot.slot_start).toISOString(), slot)
    }
    return map
  }, [selectedSlots])

  // Create a map of aggregated data for O(1) lookup
  // Key includes both start and end to handle any duration mismatches
  const aggregatedMap = useMemo(() => {
    const map = new Map<string, SlotAggregation>()
    if (aggregatedData) {
      for (const slot of aggregatedData) {
        const key = `${new Date(slot.slot_start).toISOString()}|${new Date(slot.slot_end).toISOString()}`
        map.set(key, slot)
      }
    }
    return map
  }, [aggregatedData])

  // The stored cell may be empty (row 0 is the earliest time of any day, or gridData changed); fall back to the poll's first slot
  const tabStop = gridData.slots[activeCell[0]]?.[activeCell[1]] ? activeCell : findSlotCell(gridData.slots, [0, 0], [0, 1])

  // Format time keys for display labels
  const timeLabels = useMemo(() => {
    return gridData.timeKeys.map(formatTimeLabel)
  }, [gridData.timeKeys])

  // Toggle a single slot (used by both mouse and keyboard)
  const toggleSlot = useCallback((slot: TimeSlot) => {
    if (readonly || !onSlotsChange) return
    const isSelected = selectedMap.has(slot.key)
    if (isSelected) {
      onSlotsChange(selectedSlots.filter(s => new Date(s.slot_start).toISOString() !== slot.key))
    } else {
      onSlotsChange([
        ...selectedSlots,
        {
          slot_start: slot.start.toISOString(),
          slot_end: slot.end.toISOString(),
          availability_level: availabilityLevel,
        },
      ])
    }
  }, [readonly, onSlotsChange, selectedMap, selectedSlots, availabilityLevel])

  // The selection after painting `slots` in `mode`, computed in one pass so several cells can change in one update
  const paint = useCallback((slots: TimeSlot[], mode: 'select' | 'deselect'): AvailabilitySlot[] => {
    const keys = new Set(slots.map(slot => slot.key))
    const kept = selectedSlots.filter(s => !keys.has(new Date(s.slot_start).toISOString()))
    if (mode === 'deselect') return kept
    return [...kept, ...slots.map(slot => selectedMap.get(slot.key) ?? {
      slot_start: slot.start.toISOString(),
      slot_end: slot.end.toISOString(),
      availability_level: availabilityLevel,
    })]
  }, [selectedSlots, selectedMap, availabilityLevel])

  const startPainting = useCallback((slots: TimeSlot[]) => {
    if (readonly || !onSlotsChange) return
    const mode = selectedMap.has(slots[0].key) ? 'deselect' : 'select'
    setDragMode(mode)
    setIsDragging(true)
    onSlotsChange(paint(slots, mode))
  }, [readonly, onSlotsChange, selectedMap, paint])

  // A touch that has not moved to another cell yet: a tap (toggle on release), the start of a sideways paint, or a
  // vertical swipe that the browser takes over as a scroll (pointercancel, nothing marked).
  const pendingTouch = useRef<TimeSlot | null>(null)

  // Pointer handlers: one event stream for mouse, touch and pen, so a tap is not seen twice
  // (touchstart plus its compatibility mousedown).
  const handlePointerDown = useCallback((e: React.PointerEvent<HTMLButtonElement>, slot: TimeSlot) => {
    if (e.pointerType === 'mouse') {
      if (e.button === 0) startPainting([slot])
      return
    }
    // Touch captures the pointer to the first cell; release it so pointerenter fires on the cells dragged across
    e.currentTarget.releasePointerCapture?.(e.pointerId)
    pendingTouch.current = slot
  }, [startPainting])

  const handlePointerEnter = useCallback((slot: TimeSlot) => {
    const pending = pendingTouch.current
    if (pending) {
      pendingTouch.current = null
      startPainting([pending, slot])
    } else if (isDragging && onSlotsChange) {
      onSlotsChange(paint([slot], dragMode))
    }
  }, [isDragging, onSlotsChange, paint, dragMode, startPainting])

  // Keyboard and screen-reader activation arrive as a click with no pointer press (detail 0);
  // pointer clicks were already handled on pointerdown.
  const handleClick = useCallback((e: React.MouseEvent, slot: TimeSlot) => {
    if (e.detail !== 0) return
    toggleSlot(slot)
  }, [toggleSlot])

  useEffect(() => {
    const release = () => {
      if (pendingTouch.current) toggleSlot(pendingTouch.current)
      pendingTouch.current = null
      setIsDragging(false)
    }
    const cancel = () => {
      pendingTouch.current = null
      setIsDragging(false)
    }
    window.addEventListener('pointerup', release)
    window.addEventListener('pointercancel', cancel)
    return () => {
      window.removeEventListener('pointerup', release)
      window.removeEventListener('pointercancel', cancel)
    }
  }, [toggleSlot])

  // Keyboard navigation handler (roving tabIndex within the grid); moves skip empty cells
  const handleKeyDown = useCallback((e: React.KeyboardEvent, dayIndex: number, rowIndex: number) => {
    const lastDay = gridData.slots.length - 1
    const moves: Record<string, [[number, number], [number, number]]> = {
      ArrowRight: [[dayIndex + 1, rowIndex], [1, 0]],
      ArrowLeft: [[dayIndex - 1, rowIndex], [-1, 0]],
      ArrowDown: [[dayIndex, rowIndex + 1], [0, 1]],
      ArrowUp: [[dayIndex, rowIndex - 1], [0, -1]],
      Home: [[0, rowIndex], [1, 0]],
      End: [[lastDay, rowIndex], [-1, 0]],
    }
    const move = moves[e.key]
    if (!move) return
    e.preventDefault()

    const target = findSlotCell(gridData.slots, ...move)
    if (!target) return
    const [newDay, newRow] = target
    setActiveCell(target)
    gridRef.current
      ?.querySelector<HTMLElement>(`[data-day="${newDay}"][data-row="${newRow}"]`)
      ?.focus()
  }, [gridData.slots])

  // Render mode check
  const isHeatmapMode = !!aggregatedData

  return (
    <div className="space-y-4">
      {showLegend && (
        <div className="flex flex-wrap gap-4 text-sm text-slate-600">
          {isHeatmapMode ? (
            <>
              <span className="flex items-center gap-1.5">
                <span className="w-4 h-4 rounded bg-slate-100" aria-hidden="true" />
                No responses
              </span>
              <span className="flex items-center gap-1.5">
                <span className="w-4 h-4 rounded bg-green-400" aria-hidden="true" />
                Some available
              </span>
              <span className="flex items-center gap-1.5">
                <span className="w-4 h-4 rounded bg-green-500" aria-hidden="true" />
                All available
              </span>
              <span className="flex items-center gap-1.5">
                <span className="w-4 h-4 rounded bg-yellow-300" aria-hidden="true" />
                If needed only
              </span>
            </>
          ) : (
            <>
              <span className="flex items-center gap-1.5">
                <span className="w-4 h-4 rounded bg-green-500" aria-hidden="true" />
                <span aria-hidden="true">✓</span> Available
              </span>
              <span className="flex items-center gap-1.5">
                <span className="w-4 h-4 rounded bg-yellow-400" aria-hidden="true" />
                <span aria-hidden="true">~</span> If needed
              </span>
              {!readonly && (
                <span className="text-slate-500">
                  Click, drag, or use arrow keys to select times; Space/Enter to toggle. On a touchscreen, tap a time, or drag sideways to mark several
                </span>
              )}
            </>
          )}
        </div>
      )}

      <div
        ref={gridRef}
        role="grid"
        aria-label="Availability time grid"
        aria-readonly={readonly || undefined}
        className="grid gap-px bg-slate-200 rounded-lg overflow-hidden"
        style={{
          gridTemplateColumns: `auto repeat(${gridData.slots.length}, 1fr)`,
        }}
      >
        {/* Header row - dates */}
        <div role="row" className="contents">
          <div role="columnheader" className="bg-slate-50 p-2" aria-label="Time" />
          {gridData.dateKeys.map((dateKey, dayIndex) => (
            <div
              key={dayIndex}
              role="columnheader"
              className="bg-slate-50 p-2 text-center text-xs font-medium text-slate-700"
            >
              {formatDateInTimezone(dateKey, displayTimezone)}
            </div>
          ))}
        </div>

        {/* Time rows */}
        {gridData.timeKeys.map((_timeKey, rowIndex) => (
          <div key={rowIndex} role="row" className="contents">
            <div
              role="rowheader"
              className="bg-slate-50 p-2 text-xs text-slate-500 text-right whitespace-nowrap"
            >
              {timeLabels[rowIndex] || ''}
            </div>
            {gridData.slots.map((daySlots, dayIndex) => {
              const slot = daySlots[rowIndex]
              const dateLabel = formatDateInTimezone(gridData.dateKeys[dayIndex], displayTimezone)
              const timeLabel = timeLabels[rowIndex] || ''

              if (!slot) {
                return (
                  <div
                    key={dayIndex}
                    role="gridcell"
                    aria-label={`${timeLabel} on ${dateLabel}: not available`}
                    className="bg-slate-100"
                  />
                )
              }

              const selectedSlot = selectedMap.get(slot.key)
              const isSelected = !!selectedSlot
              const aggregatedKey = `${slot.start.toISOString()}|${slot.end.toISOString()}`
              const aggregated = aggregatedMap.get(aggregatedKey)

              let cellStyle: React.CSSProperties = {}

              // Compute color class separately so it can be shared between
              // the read-only div and the interactive button
              let colorClass = 'bg-white'
              if (isHeatmapMode && aggregated) {
                cellStyle.background = getHeatmapColor(
                  aggregated.available_count,
                  aggregated.if_needed_count,
                  totalResponses
                )
                colorClass = ''
              } else if (isSelected) {
                colorClass = selectedSlot?.availability_level === 2 ? 'bg-yellow-400' : 'bg-green-500'
              }

              const baseCellClass = `min-h-[32px] flex items-center justify-center text-xs font-medium transition-colors ${colorClass}`

              // Build accessible label
              let ariaLabel: string
              if (isHeatmapMode && aggregated) {
                ariaLabel = `${timeLabel} on ${dateLabel}: ${aggregated.available_count} available, ${aggregated.if_needed_count} if needed${aggregated.respondents.length ? ` (${aggregated.respondents.join(', ')})` : ''}`
              } else if (isSelected) {
                const levelLabel = selectedSlot?.availability_level === 2 ? 'if needed' : 'available'
                ariaLabel = `${timeLabel} on ${dateLabel}: selected as ${levelLabel}`
              } else {
                ariaLabel = `${timeLabel} on ${dateLabel}: not selected`
              }

              const isActive = tabStop?.[0] === dayIndex && tabStop?.[1] === rowIndex

              if (readonly || isHeatmapMode) {
                return (
                  <div
                    key={dayIndex}
                    role="gridcell"
                    aria-label={ariaLabel}
                    className={baseCellClass}
                    style={cellStyle}
                    title={
                      aggregated
                        ? `${aggregated.available_count} available, ${aggregated.if_needed_count} if needed\n${aggregated.respondents.join(', ')}`
                        : undefined
                    }
                  >
                    {isHeatmapMode && aggregated && aggregated.total_count > 0 && (
                      <span className="text-slate-700">{aggregated.available_count}</span>
                    )}
                  </div>
                )
              }

              // Interactive cell: button for keyboard + screen reader support
              const buttonClass = `w-full h-full min-h-[32px] max-sm:min-h-11 touch-pan-y select-none flex items-center justify-center text-xs font-medium transition-colors cursor-pointer hover:opacity-80 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-inset ${colorClass}`

              return (
                <div key={dayIndex} role="gridcell">
                  <button
                    type="button"
                    aria-pressed={isSelected}
                    aria-label={ariaLabel}
                    tabIndex={isActive ? 0 : -1}
                    data-slot-key={slot.key}
                    data-day={dayIndex}
                    data-row={rowIndex}
                    className={buttonClass}
                    style={cellStyle}
                    onPointerDown={(e) => handlePointerDown(e, slot)}
                    onPointerEnter={() => handlePointerEnter(slot)}
                    onClick={(e) => handleClick(e, slot)}
                    onFocus={() => setActiveCell([dayIndex, rowIndex])}
                    onKeyDown={(e) => handleKeyDown(e, dayIndex, rowIndex)}
                  >
                    {/* Text indicator supplements color (WCAG 1.4.1 Use of Color) */}
                    {isSelected && (
                      <span aria-hidden="true" className="select-none">
                        {selectedSlot?.availability_level === 2 ? '~' : '✓'}
                      </span>
                    )}
                  </button>
                </div>
              )
            })}
          </div>
        ))}
      </div>
    </div>
  )
}

export default PollGrid
