const relative = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto', style: 'narrow' })

/** A short age such as "2 days ago". Older times fall back to a date, and times after `now` count as now. */
export function ago(iso: string, now: number) {
  const minutes = Math.min(0, Math.round((new Date(iso).getTime() - now) / 60_000))
  if (Math.abs(minutes) < 60) return relative.format(minutes, 'minute')
  const hours = Math.round(minutes / 60)
  if (Math.abs(hours) < 24) return relative.format(hours, 'hour')
  const days = Math.round(hours / 24)
  return Math.abs(days) < 30 ? relative.format(days, 'day') : new Date(iso).toLocaleDateString()
}
