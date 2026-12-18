import { describe, expect, it } from 'vitest'
import { ago } from './relative-time'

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
