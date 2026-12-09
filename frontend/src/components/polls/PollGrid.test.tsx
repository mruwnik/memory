import { describe, it, expect, vi } from 'vitest'
import { useState, type ComponentProps } from 'react'
import { render, renderWithUser, screen, within, fireEvent } from '@/test/utils'
import PollGrid from './PollGrid'
import type { AvailabilitySlot, SlotAggregation } from '@/hooks/usePolls'

// Use UTC so date/time-key grouping is deterministic regardless of the
// machine running the tests.
const TZ = 'UTC'

// 2024-01-15 09:00 -> 11:00 UTC, hourly slots => two slots (09:00, 10:00) on one day.
const START = new Date('2024-01-15T09:00:00.000Z')
const END = new Date('2024-01-15T11:00:00.000Z')

const SLOT_09 = '2024-01-15T09:00:00.000Z'
const SLOT_10 = '2024-01-15T10:00:00.000Z'

function renderGrid(props: Partial<ComponentProps<typeof PollGrid>> = {}) {
  const onSlotsChange = vi.fn()
  const result = renderWithUser(
    <PollGrid
      datetimeStart={START}
      datetimeEnd={END}
      slotDurationMinutes={60}
      displayTimezone={TZ}
      selectedSlots={[]}
      onSlotsChange={onSlotsChange}
      {...props}
    />,
  )
  return { onSlotsChange, ...result }
}

describe('PollGrid - structure', () => {
  it('renders a grid with one interactive button per generated slot', () => {
    renderGrid()
    // Two slots -> two interactive cell buttons.
    const buttons = screen.getAllByRole('button')
    expect(buttons).toHaveLength(2)
  })

  it('omits partial trailing slots that overrun the end time', () => {
    // 09:00 -> 10:30 with hourly slots: only the 09:00 slot fits fully.
    renderGrid({ datetimeEnd: new Date('2024-01-15T10:30:00.000Z') })
    expect(screen.getAllByRole('button')).toHaveLength(1)
  })

  it('produces more rows for finer slot durations', () => {
    renderGrid({ slotDurationMinutes: 30 })
    // 09:00 -> 11:00 in 30-min slots = 4 slots.
    expect(screen.getAllByRole('button')).toHaveLength(4)
  })

  it('labels unselected interactive cells as "not selected"', () => {
    renderGrid()
    expect(
      screen.getByLabelText(/9:00 AM on .*: not selected/),
    ).toBeInTheDocument()
  })

  it('exposes the grid region with an accessible name', () => {
    renderGrid()
    expect(
      screen.getByRole('grid', { name: 'Availability time grid' }),
    ).toBeInTheDocument()
  })
})

describe('PollGrid - daily window', () => {
  it.each([
    // Three days, nine to five in New York, viewed from UTC: 8 hourly slots a day.
    ['2024-01-15T14:00:00.000Z', '2024-01-17T22:00:00.000Z', { timezone: 'America/New_York', startHour: 9, endHour: 17 }, 'UTC', 24],
    // Across the 2026-03-08 DST change: still 8 a day for 5 days.
    ['2026-03-06T14:00:00.000Z', '2026-03-10T21:00:00.000Z', { timezone: 'America/New_York', startHour: 9, endHour: 17 }, 'America/New_York', 40],
    // A window running to midnight.
    ['2024-01-15T20:00:00.000Z', '2024-01-17T00:00:00.000Z', { timezone: 'UTC', startHour: 20, endHour: 24 }, 'UTC', 8],
  ])('offers only the daily hours from %s to %s', (start, end, dailyWindow, displayTimezone, count) => {
    renderGrid({ datetimeStart: new Date(start), datetimeEnd: new Date(end), dailyWindow, displayTimezone })
    expect(screen.getAllByRole('button')).toHaveLength(count)
  })

  it('offers no night hours on middle days', () => {
    renderGrid({
      datetimeStart: new Date('2026-03-06T14:00:00.000Z'),
      datetimeEnd: new Date('2026-03-10T21:00:00.000Z'),
      dailyWindow: { timezone: 'America/New_York', startHour: 9, endHour: 17 },
      displayTimezone: 'America/New_York',
    })
    expect(screen.queryAllByLabelText(/^(8:00 AM|5:00 PM|2:00 AM) on /)).toHaveLength(0)
  })
})

describe('PollGrid - selection legend', () => {
  it('shows the selection hint when interactive', () => {
    renderGrid()
    expect(
      screen.getByText(/Click, drag, or use arrow keys to select times/),
    ).toBeInTheDocument()
  })

  it('hides the selection hint when readonly', () => {
    renderGrid({ readonly: true })
    expect(
      screen.queryByText(/Click, drag, or use arrow keys to select times/),
    ).not.toBeInTheDocument()
  })

  it('hides the legend entirely when showLegend is false', () => {
    renderGrid({ showLegend: false })
    expect(screen.queryByText('Available')).not.toBeInTheDocument()
  })

  it('shows heatmap legend in heatmap mode', () => {
    renderGrid({ aggregatedData: [], readonly: true, onSlotsChange: undefined })
    expect(screen.getByText('No responses')).toBeInTheDocument()
    expect(screen.getByText('All available')).toBeInTheDocument()
    expect(screen.getByText('If needed only')).toBeInTheDocument()
  })
})

describe('PollGrid - mouse selection', () => {
  it('selects a slot on mouse down when not already selected', async () => {
    const { onSlotsChange } = renderGrid()
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    expect(onSlotsChange).toHaveBeenCalledWith([
      expect.objectContaining({ slot_start: SLOT_09, availability_level: 1 }),
    ])
  })

  it('uses availabilityLevel 2 ("if needed") when painting that level', () => {
    const { onSlotsChange } = renderGrid({ availabilityLevel: 2 })
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    expect(onSlotsChange).toHaveBeenCalledWith([
      expect.objectContaining({ slot_start: SLOT_09, availability_level: 2 }),
    ])
  })

  it('deselects a slot on mouse down when already selected', () => {
    const selected: AvailabilitySlot[] = [
      { slot_start: SLOT_09, slot_end: SLOT_10, availability_level: 1 },
    ]
    const { onSlotsChange } = renderGrid({ selectedSlots: selected })
    const cell = screen.getByLabelText(/9:00 AM on .*: selected as available/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    expect(onSlotsChange).toHaveBeenCalledWith([])
  })

  it('continues painting onto a new cell once a drag is in progress', () => {
    // After pointerdown sets isDragging, a pointerenter on another cell paints it.
    // (selectedSlots is controlled by the parent; here both adds start from the
    // same empty baseline since the mock does not feed state back.)
    const { onSlotsChange, rerender } = renderGrid()
    const first = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerDown(first, { pointerType: 'mouse', button: 0 })
    // Force a re-render so the isDragging state update is committed.
    rerender(
      <PollGrid
        datetimeStart={START}
        datetimeEnd={END}
        slotDurationMinutes={60}
        displayTimezone={TZ}
        selectedSlots={[]}
        onSlotsChange={onSlotsChange}
      />,
    )
    const second = screen.getByLabelText(/10:00 AM on .*: not selected/)
    fireEvent.pointerEnter(second, { pointerType: 'mouse' })
    expect(onSlotsChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ slot_start: SLOT_10 }),
    ])
  })

  it('does not paint on mouse enter when no drag is in progress', () => {
    const { onSlotsChange } = renderGrid()
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerEnter(cell, { pointerType: 'mouse' })
    expect(onSlotsChange).not.toHaveBeenCalled()
  })

  it('renders a selected slot with the checkmark indicator', () => {
    const selected: AvailabilitySlot[] = [
      { slot_start: SLOT_09, slot_end: SLOT_10, availability_level: 1 },
    ]
    renderGrid({ selectedSlots: selected })
    const cell = screen.getByLabelText(/9:00 AM on .*: selected as available/)
    expect(within(cell).getByText('✓')).toBeInTheDocument()
  })

  it('renders an "if needed" slot with the tilde indicator', () => {
    const selected: AvailabilitySlot[] = [
      { slot_start: SLOT_09, slot_end: SLOT_10, availability_level: 2 },
    ]
    renderGrid({ selectedSlots: selected })
    const cell = screen.getByLabelText(/9:00 AM on .*: selected as if needed/)
    expect(within(cell).getByText('~')).toBeInTheDocument()
  })
})

// Feeds selections back like PollRespond does, so a second event sees the first one's result.
function StatefulGrid({ initial = [] }: { initial?: AvailabilitySlot[] }) {
  const [slots, setSlots] = useState<AvailabilitySlot[]>(initial)
  return (
    <PollGrid
      datetimeStart={START}
      datetimeEnd={END}
      slotDurationMinutes={60}
      displayTimezone={TZ}
      selectedSlots={slots}
      onSlotsChange={setSlots}
    />
  )
}

// What a browser dispatches for one finger tap on a cell, compatibility mouse events included.
function tap(cell: HTMLElement) {
  fireEvent.pointerDown(cell, { pointerType: 'touch', pointerId: 7 })
  fireEvent.touchStart(cell)
  fireEvent.pointerUp(cell, { pointerType: 'touch', pointerId: 7 })
  fireEvent.touchEnd(cell)
  fireEvent.mouseDown(cell)
  fireEvent.mouseUp(cell)
  fireEvent.click(cell, { detail: 1 })
}

describe('PollGrid - touch selection', () => {
  it('a tap selects the slot once rather than selecting and deselecting it', () => {
    render(<StatefulGrid />)
    tap(screen.getByLabelText(/9:00 AM on .*: not selected/))
    expect(screen.getByLabelText(/9:00 AM on .*: selected as available/)).toBeInTheDocument()
  })

  it('a tap on a selected slot deselects it', () => {
    render(<StatefulGrid initial={[{ slot_start: SLOT_09, slot_end: SLOT_10, availability_level: 1 }]} />)
    tap(screen.getByLabelText(/9:00 AM on .*: selected as available/))
    expect(screen.getByLabelText(/9:00 AM on .*: not selected/)).toBeInTheDocument()
  })

  it('a touch drag paints every cell it crosses', () => {
    render(<StatefulGrid />)
    const first = screen.getByLabelText(/9:00 AM on .*: not selected/)
    const release = vi.fn()
    first.releasePointerCapture = release
    fireEvent.pointerDown(first, { pointerType: 'touch', pointerId: 7 })
    fireEvent.pointerEnter(screen.getByLabelText(/10:00 AM on .*: not selected/), { pointerType: 'touch', pointerId: 7 })
    expect(release).toHaveBeenCalledWith(7)
    expect(screen.getAllByLabelText(/selected as available/)).toHaveLength(2)
  })

  it('stops painting once the touch ends', () => {
    render(<StatefulGrid />)
    fireEvent.pointerDown(screen.getByLabelText(/9:00 AM on .*: not selected/), { pointerType: 'touch', pointerId: 7 })
    fireEvent.pointerUp(window, { pointerType: 'touch', pointerId: 7 })
    fireEvent.pointerEnter(screen.getByLabelText(/10:00 AM on .*: not selected/), { pointerType: 'touch', pointerId: 7 })
    expect(screen.getAllByLabelText(/selected as available/)).toHaveLength(1)
  })

  it('a vertical swipe scrolls the page instead of marking slots', () => {
    render(<StatefulGrid />)
    const first = screen.getByLabelText(/9:00 AM on .*: not selected/)
    expect(first).toHaveClass('touch-pan-y')
    fireEvent.pointerDown(first, { pointerType: 'touch', pointerId: 7 })
    fireEvent.pointerCancel(window, { pointerType: 'touch', pointerId: 7 })
    fireEvent.pointerEnter(screen.getByLabelText(/10:00 AM on .*: not selected/), { pointerType: 'touch', pointerId: 7 })
    expect(screen.queryAllByLabelText(/selected as available/)).toHaveLength(0)
  })

  it('a mouse click selects the slot once', () => {
    render(<StatefulGrid />)
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    fireEvent.mouseDown(cell)
    fireEvent.pointerUp(cell, { pointerType: 'mouse', button: 0 })
    fireEvent.mouseUp(cell)
    fireEvent.click(cell, { detail: 1 })
    expect(screen.getByLabelText(/9:00 AM on .*: selected as available/)).toBeInTheDocument()
  })

  it('ignores a right-button press', () => {
    const { onSlotsChange } = renderGrid()
    fireEvent.pointerDown(screen.getByLabelText(/9:00 AM on .*: not selected/), { pointerType: 'mouse', button: 2 })
    expect(onSlotsChange).not.toHaveBeenCalled()
  })
})

describe('PollGrid - keyboard selection', () => {
  it('a screen-reader activation (click with no pointer press) toggles the slot', () => {
    const { onSlotsChange } = renderGrid()
    fireEvent.click(screen.getByLabelText(/9:00 AM on .*: not selected/), { detail: 0 })
    expect(onSlotsChange).toHaveBeenCalledWith([
      expect.objectContaining({ slot_start: SLOT_09 }),
    ])
  })


  it('toggles the focused slot on Enter', async () => {
    const { user, onSlotsChange } = renderGrid()
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    cell.focus()
    await user.keyboard('{Enter}')
    expect(onSlotsChange).toHaveBeenCalledTimes(1)
    expect(onSlotsChange).toHaveBeenCalledWith([
      expect.objectContaining({ slot_start: SLOT_09 }),
    ])
  })

  it('toggles the focused slot on Space', async () => {
    const { user, onSlotsChange } = renderGrid()
    const cell = screen.getByLabelText(/9:00 AM on .*: not selected/)
    cell.focus()
    await user.keyboard(' ')
    expect(onSlotsChange).toHaveBeenCalledTimes(1)
    expect(onSlotsChange).toHaveBeenCalledWith([
      expect.objectContaining({ slot_start: SLOT_09 }),
    ])
  })

  it('moves focus down with ArrowDown', async () => {
    const { user } = renderGrid()
    const first = screen.getByLabelText(/9:00 AM on .*: not selected/)
    first.focus()
    await user.keyboard('{ArrowDown}')
    expect(screen.getByLabelText(/10:00 AM on .*: not selected/)).toHaveFocus()
  })

  it('clamps focus at the top with ArrowUp', async () => {
    const { user } = renderGrid()
    const first = screen.getByLabelText(/9:00 AM on .*: not selected/)
    first.focus()
    await user.keyboard('{ArrowUp}')
    expect(first).toHaveFocus()
  })

  // Day 0 starts at 10:00 and day 1 ends at 10:00, so the top-left cell (00:00 on day 0) is empty.
  const ragged = { datetimeStart: new Date('2024-01-15T10:00:00.000Z'), datetimeEnd: new Date('2024-01-16T11:00:00.000Z') }
  const tabStops = () => screen.getAllByRole('button').filter(b => b.tabIndex === 0)

  it('Tab reaches the first slot when the top-left cell is empty', async () => {
    const { user } = renderGrid(ragged)
    expect(tabStops()).toHaveLength(1)
    await user.tab()
    expect(document.activeElement).toHaveAttribute('data-slot-key', '2024-01-15T10:00:00.000Z')
  })

  it.each([
    ['{ArrowUp}', '2024-01-15T10:00:00.000Z'],
    ['{ArrowLeft}', '2024-01-16T00:00:00.000Z'],
    ['{Home}', '2024-01-16T00:00:00.000Z'],
  ])('%s toward empty cells keeps focus and the tab stop on %s', async (key, slotKey) => {
    const { user } = renderGrid(ragged)
    const cell = document.querySelector<HTMLElement>(`[data-slot-key="${slotKey}"]`)!
    cell.focus()
    await user.keyboard(key)
    expect(cell).toHaveFocus()
    expect(tabStops()).toEqual([cell])
  })
})

describe('PollGrid - readonly mode', () => {
  it('renders gridcells without buttons and ignores clicks', () => {
    const selected: AvailabilitySlot[] = [
      { slot_start: SLOT_09, slot_end: SLOT_10, availability_level: 1 },
    ]
    const onSlotsChange = vi.fn()
    render(
      <PollGrid
        datetimeStart={START}
        datetimeEnd={END}
        slotDurationMinutes={60}
        displayTimezone={TZ}
        selectedSlots={selected}
        onSlotsChange={onSlotsChange}
        readonly
      />,
    )
    expect(screen.queryAllByRole('button')).toHaveLength(0)
    const cell = screen.getByLabelText(/9:00 AM on .*: selected as available/)
    fireEvent.pointerDown(cell, { pointerType: 'mouse', button: 0 })
    expect(onSlotsChange).not.toHaveBeenCalled()
  })
})

describe('PollGrid - heatmap mode', () => {
  const aggregated: SlotAggregation[] = [
    {
      slot_start: SLOT_09,
      slot_end: SLOT_10,
      available_count: 3,
      if_needed_count: 1,
      total_count: 4,
      respondents: ['Alice', 'Bob', 'Carol'],
    },
  ]

  it('renders the available count inside aggregated cells', () => {
    render(
      <PollGrid
        datetimeStart={START}
        datetimeEnd={END}
        slotDurationMinutes={60}
        displayTimezone={TZ}
        selectedSlots={[]}
        aggregatedData={aggregated}
        totalResponses={4}
        readonly
      />,
    )
    const cell = screen.getByLabelText(/9:00 AM on .*: 3 available, 1 if needed/)
    expect(within(cell).getByText('3')).toBeInTheDocument()
  })

  it('names the respondents in the tooltip and accessible label of aggregated cells', () => {
    render(
      <PollGrid
        datetimeStart={START}
        datetimeEnd={END}
        slotDurationMinutes={60}
        displayTimezone={TZ}
        selectedSlots={[]}
        aggregatedData={aggregated}
        totalResponses={4}
        readonly
      />,
    )
    const cell = screen.getByLabelText(/9:00 AM on .*: 3 available, 1 if needed/)
    expect(cell).toHaveAttribute('title', expect.stringContaining('Alice, Bob, Carol'))
    expect(cell).toHaveAccessibleName(expect.stringContaining('(Alice, Bob, Carol)'))
  })

  it('renders no buttons in heatmap mode', () => {
    render(
      <PollGrid
        datetimeStart={START}
        datetimeEnd={END}
        slotDurationMinutes={60}
        displayTimezone={TZ}
        selectedSlots={[]}
        aggregatedData={aggregated}
        totalResponses={4}
      />,
    )
    expect(screen.queryAllByRole('button')).toHaveLength(0)
  })
})
