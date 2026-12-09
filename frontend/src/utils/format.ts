/** Dollars to the cent. A non-zero amount under a cent shows as "<$0.01" rather than "$0.00" or six decimals. */
export const formatCost = (amount: number | string): string => {
  const usd = Number(amount)
  return usd > 0 && usd < 0.01 ? '<$0.01' : `$${usd.toFixed(2)}`
}

const BYTE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB']

/** A byte count in the largest unit (up to TB) that keeps it at least 1, to one decimal place above bytes. */
export const formatBytes = (bytes: number): string => {
  const unit = Math.min(BYTE_UNITS.length - 1, Math.floor(Math.log(Math.max(bytes, 1)) / Math.log(1024)))
  return unit === 0 ? `${bytes} B` : `${(bytes / 1024 ** unit).toFixed(1)} ${BYTE_UNITS[unit]}`
}

/** A Date's calendar day on the local clock, as YYYY-MM-DD (what a date input holds). */
export const localDate = (d: Date): string =>
  [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'), String(d.getDate()).padStart(2, '0')].join('-')

/**
 * A chart bucket's start, as much of it as tells buckets apart: the day for day
 * buckets (which are UTC days), the day and time when buckets span days, else the time.
 */
export const formatBucket = (iso: string, minutes: number): string => {
  const date = new Date(iso)
  if (minutes >= 1440) return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })
  const time = { hour: '2-digit', minute: '2-digit', hour12: false } as const
  if (minutes > 60) return date.toLocaleString(undefined, { month: 'short', day: 'numeric', ...time })
  return date.toLocaleTimeString(undefined, time)
}
