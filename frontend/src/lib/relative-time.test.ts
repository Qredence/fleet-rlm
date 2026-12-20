import { describe, expect, it } from 'vitest'
import { ago, formatTimestamp } from './relative-time'

const now = Date.parse('2026-12-18T12:00:00Z')

describe('ago', () => {
  it('counts back in the largest whole unit', () => {
    expect(ago('2026-12-18T11:50:00Z', now)).toMatch(/10/)
    expect(ago('2026-12-18T09:00:00Z', now)).toMatch(/3/)
  })

  it('never shows a future age for something saved after the panel opened', () => {
    expect(ago('2026-12-18T12:10:00Z', now)).toBe(ago('2026-12-18T12:00:00Z', now))
  })
})

describe('formatTimestamp', () => {
  it('falls back to the empty label or the original text', () => {
    expect(formatTimestamp(null)).toBe('—')
    expect(formatTimestamp(undefined, 'Never tested')).toBe('Never tested')
    expect(formatTimestamp('not a date')).toBe('not a date')
    // Built from local time, so the day is the same in every timezone.
    expect(formatTimestamp(new Date(2026, 11, 18, 12).toISOString())).toMatch(/18/)
  })
})
