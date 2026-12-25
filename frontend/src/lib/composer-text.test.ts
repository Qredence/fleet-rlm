import { describe, expect, it } from 'vitest'
import type { Skill } from './api'
import { pinnedSkills, replaceToken, tokenAt } from './composer-text'

const skills: Skill[] = ['pdf', 'pdf-reader', 'web_search'].map((name) => ({ name, description: '' }))

describe('tokenAt', () => {
  it.each([
    ['@', { trigger: '@', query: '', start: 0, end: 1 }],
    ['Use /PDF', { trigger: '/', query: 'pdf', start: 4, end: 8 }],
    ['(@sources/data.csv', { trigger: '@', query: 'sources/data.csv', start: 1, end: 18 }],
    ['@données', { trigger: '@', query: 'données', start: 0, end: 8 }],
  ])('reads the word that ends at the caret in %j', (text, token) => {
    expect(tokenAt(text, text.length)).toEqual(token)
  })

  it.each(['me@example.com', 'and/or', '/usr/bin', '/notes.md', '@data then'])('finds none at the end of %j', (text) => {
    expect(tokenAt(text, text.length)).toBeNull()
  })

  it('covers the whole word when the caret is inside it', () => {
    expect(tokenAt('Use /pdf-reader now', 8)).toEqual({ trigger: '/', query: 'pdf', start: 4, end: 15 })
  })
})

describe('replaceToken', () => {
  const swap = (text: string, caret: number, insert: string) => replaceToken(text, tokenAt(text, caret)!, insert)

  it('adds one space after what it inserts', () => {
    expect(swap('Use /pdf', 8, '/pdf-reader')).toEqual({ text: 'Use /pdf-reader ', caret: 16 })
    expect(swap('Use /pdf now', 8, '/pdf-reader')).toEqual({ text: 'Use /pdf-reader now', caret: 16 })
  })

  it('leaves no double space when it removes a word', () => {
    expect(swap('Total @data now', 11, '')).toEqual({ text: 'Total now', caret: 6 })
    expect(swap('@data now', 5, '')).toEqual({ text: 'now', caret: 0 })
  })
})

describe('pinnedSkills', () => {
  it('reads each known Skill once, in order', () => {
    expect(pinnedSkills('/web_search then /pdf-reader, (/web_search) and /unknown.', skills)).toEqual(['web_search', 'pdf-reader'])
    expect(pinnedSkills('End with /pdf.', skills)).toEqual(['pdf'])
  })

  it('ignores paths, addresses and parts of words', () => {
    expect(pinnedSkills('/pdf/readme a/pdf /pdf.md https://x.test/pdf /pdfs', skills)).toEqual([])
  })
})
