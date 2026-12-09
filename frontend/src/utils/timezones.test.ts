import { describe, it, expect, vi, afterEach } from 'vitest'
import {
  COMMON_TIMEZONES,
  getBrowserTimezone,
  getUtcOffset,
  formatTimezone,
  formatHour,
  toUTCDatetime,
  fromUTCToLocal,
  formatDateInTimezone,
  formatTimeInTimezone,
  formatSlotTime,
  getTimeKey,
  getDateKey,
  formatShortDate,
  setUserTimezone,
  resetUserTimezone,
  getUserTimezone,
  formatUserDate,
  formatUserDateTime,
  formatUserTime,
} from './timezones'

describe('COMMON_TIMEZONES', () => {
  it('includes UTC and a broad geographic spread', () => {
    expect(COMMON_TIMEZONES).toContain('UTC')
    expect(COMMON_TIMEZONES).toContain('Europe/Warsaw')
    expect(COMMON_TIMEZONES).toContain('Asia/Tokyo')
    expect(COMMON_TIMEZONES).toContain('America/New_York')
  })

  it('has no duplicate entries', () => {
    expect(new Set(COMMON_TIMEZONES).size).toBe(COMMON_TIMEZONES.length)
  })
})

describe('getBrowserTimezone', () => {
  it('returns the browser-resolved IANA timezone', () => {
    const spy = vi
      .spyOn(Intl, 'DateTimeFormat')
      .mockReturnValue({
        resolvedOptions: () => ({ timeZone: 'America/Chicago' }),
      } as unknown as Intl.DateTimeFormat)
    expect(getBrowserTimezone()).toBe('America/Chicago')
    spy.mockRestore()
  })
})

describe('getUtcOffset', () => {
  it('formats a known offset as UTC-prefixed', () => {
    // New York is UTC-5 or UTC-4 depending on DST; assert the prefix + sign.
    const offset = getUtcOffset('America/New_York')
    expect(offset).toMatch(/^UTC-[45]$/)
  })

  it('returns the UTC+0 offset for the UTC zone', () => {
    // The runtime reports a numeric offset ("GMT+0" -> "UTC+0"), not a bare "UTC".
    expect(getUtcOffset('UTC')).toBe('UTC+0')
  })

  it('returns empty string for an invalid timezone', () => {
    expect(getUtcOffset('Not/AZone')).toBe('')
  })
})

describe('formatTimezone', () => {
  it('replaces underscores and appends the offset', () => {
    const result = formatTimezone('America/New_York')
    expect(result).toContain('America/New York')
    expect(result).toMatch(/\(UTC-[45]\)$/)
  })

  it('omits the parenthetical when no offset is resolvable', () => {
    expect(formatTimezone('Not/AZone')).toBe('Not/AZone')
  })
})

describe('formatHour', () => {
  it.each([
    [0, '12:00 AM'],
    [24, '12:00 AM'],
    [12, '12:00 PM'],
    [1, '1:00 AM'],
    [11, '11:00 AM'],
    [13, '1:00 PM'],
    [23, '11:00 PM'],
  ])('formats hour %i as %s', (hour, expected) => {
    expect(formatHour(hour)).toBe(expected)
  })
})

describe('toUTCDatetime', () => {
  it.each([
    // Month and year boundaries where the zone's day differs from the UTC one.
    ['2026-01-31', 17, 'Asia/Tokyo', '2026-01-31T08:00:00.000Z'],
    ['2026-01-31', 23, 'Europe/Warsaw', '2026-01-31T22:00:00.000Z'],
    ['2026-02-01', 7, 'America/Los_Angeles', '2026-02-01T15:00:00.000Z'],
    ['2026-02-01', 4, 'America/New_York', '2026-02-01T09:00:00.000Z'],
    ['2026-12-31', 20, 'America/New_York', '2027-01-01T01:00:00.000Z'],
    ['2027-01-01', 8, 'Pacific/Auckland', '2026-12-31T19:00:00.000Z'],
    // Hour 24 is the midnight that ends the day.
    ['2026-01-31', 24, 'UTC', '2026-02-01T00:00:00.000Z'],
    // Half- and three-quarter-hour zones.
    ['2026-01-15', 9, 'Asia/Kolkata', '2026-01-15T03:30:00.000Z'],
    ['2026-01-15', 9, 'Asia/Kathmandu', '2026-01-15T03:15:00.000Z'],
    // Either side of a DST change.
    ['2026-03-08', 1, 'America/New_York', '2026-03-08T06:00:00.000Z'],
    ['2026-03-08', 9, 'America/New_York', '2026-03-08T13:00:00.000Z'],
    ['2026-11-01', 9, 'America/New_York', '2026-11-01T14:00:00.000Z'],
  ])('reads %s %i:00 in %s as %s', (date, hour, zone, expected) => {
    expect(toUTCDatetime(date, hour, zone)).toBe(expected)
  })
})

describe('toUTCDatetime / fromUTCToLocal roundtrip', () => {
  it('converts Warsaw 9am in January to 08:00 UTC', () => {
    expect(toUTCDatetime('2024-01-15', 9, 'Europe/Warsaw')).toBe(
      '2024-01-15T08:00:00.000Z',
    )
  })

  it('converts UTC zone identically (no offset)', () => {
    expect(toUTCDatetime('2024-06-01', 14, 'UTC')).toBe(
      '2024-06-01T14:00:00.000Z',
    )
  })

  it.each([
    ['Europe/Warsaw', '2024-01-15', 9],
    ['America/New_York', '2024-07-04', 18],
    ['Asia/Tokyo', '2024-03-10', 8],
    ['Pacific/Auckland', '2024-12-25', 23],
  ])('roundtrips %s %s hour %i', (tz, date, hour) => {
    const utc = toUTCDatetime(date, hour, tz)
    expect(fromUTCToLocal(utc, tz)).toEqual({ date, hour })
  })

  it('roundtrips local midnight as hour 0 (h23 cycle, not 24)', () => {
    // Regression guard: with hourCycle 'h23' a midnight local hour comes back
    // as 0, preserving the date and not mis-keying the slot as hour 24.
    const utc = toUTCDatetime('2024-03-10', 0, 'Asia/Tokyo')
    expect(fromUTCToLocal(utc, 'Asia/Tokyo')).toEqual({
      date: '2024-03-10',
      hour: 0,
    })
  })
})

describe('fromUTCToLocal', () => {
  it('returns YYYY-MM-DD date and 0-23 hour', () => {
    const result = fromUTCToLocal('2024-01-15T08:00:00.000Z', 'Europe/Warsaw')
    expect(result).toEqual({ date: '2024-01-15', hour: 9 })
  })
})

describe('formatDateInTimezone', () => {
  it('accepts an ISO string and formats the default short date', () => {
    const out = formatDateInTimezone('2024-01-15T12:00:00Z', 'UTC')
    expect(out).toMatch(/Jan 15/)
  })

  it('accepts a Date object and custom options', () => {
    const out = formatDateInTimezone(new Date('2024-01-15T12:00:00Z'), 'UTC', {
      year: 'numeric',
    })
    expect(out).toBe('2024')
  })
})

describe('formatTimeInTimezone', () => {
  it('formats a time with default 12-hour options', () => {
    const out = formatTimeInTimezone('2024-01-15T13:30:00Z', 'UTC')
    expect(out).toMatch(/1:30/)
    expect(out).toMatch(/PM/)
  })
})

describe('formatSlotTime', () => {
  it('joins date and a start-end time range', () => {
    const out = formatSlotTime(
      '2024-01-15T09:00:00Z',
      '2024-01-15T10:00:00Z',
      'UTC',
    )
    expect(out).toMatch(/Jan 15/)
    expect(out).toMatch(/-/)
  })
})

describe('getTimeKey / getDateKey', () => {
  it('returns a 24-hour HH:MM time key', () => {
    expect(getTimeKey(new Date('2024-01-15T13:05:00Z'), 'UTC')).toBe('13:05')
  })

  it('returns a locale date key', () => {
    expect(getDateKey(new Date('2024-01-15T13:05:00Z'), 'UTC')).toMatch(/2024/)
  })
})

describe('formatShortDate', () => {
  it('formats an ISO date string with month/day/year', () => {
    const out = formatShortDate('2024-01-15')
    expect(out).toMatch(/Jan/)
    expect(out).toMatch(/2024/)
  })
})

describe('user timezone formatters', () => {
  afterEach(resetUserTimezone)

  it.each([
    ['Asia/Tokyo', 'Jan 16, 2024, 8:30 AM', 'Jan 16, 2024', '8:30 AM'],
    ['America/Los_Angeles', 'Jan 15, 2024, 3:30 PM', 'Jan 15, 2024', '3:30 PM'],
  ])('shows an instant on %s\'s clock', (tz, dateTime, date, time) => {
    setUserTimezone(tz)
    const instant = '2024-01-15T23:30:00Z'
    expect(formatUserDateTime(instant)).toBe(dateTime)
    expect(formatUserDate(instant)).toBe(date)
    expect(formatUserTime(instant)).toBe(time)
  })

  it('falls back to the browser timezone when reset or given none', () => {
    setUserTimezone('Asia/Tokyo')
    resetUserTimezone()
    expect(getUserTimezone()).toBe(getBrowserTimezone())
    setUserTimezone('Asia/Tokyo')
    setUserTimezone('')
    expect(getUserTimezone()).toBe(getBrowserTimezone())
  })
})
