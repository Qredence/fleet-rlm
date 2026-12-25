import type { Skill } from './api'

/** The @file or /skill word being typed. */
export interface ComposerToken {
  trigger: '@' | '/'
  query: string
  start: number
  end: number
}

const beforeCaret = /(?:^|[\s([{])([@/])([\p{L}\p{N}_./-]*)$/u
const afterCaret = /^[\p{L}\p{N}_./-]*/u
// A name followed by more of a path, such as /usr/bin or /notes.md, is text.
const skillNames = /(?<=^|[\s([{])\/([\p{L}\p{N}_-]+)(?![\p{L}\p{N}_/-]|\.[\p{L}\p{N}])/gu

export function tokenAt(text: string, caret: number): ComposerToken | null {
  const match = beforeCaret.exec(text.slice(0, caret))
  if (!match) return null
  const [, trigger, query] = match
  const rest = afterCaret.exec(text.slice(caret))?.[0] ?? ''
  if (trigger === '/' && /[./]/.test(query + rest)) return null
  return {
    trigger: trigger === '@' ? '@' : '/',
    query: query.toLowerCase(),
    start: caret - query.length - 1,
    end: caret + rest.length,
  }
}

/** Swaps a token for other text, keeping one space before what follows. */
export function replaceToken(text: string, { start, end }: ComposerToken, insert: string) {
  const before = text.slice(0, start)
  const after = text.slice(end)
  if (!insert) {
    const joined = /(?:^|\s)$/.test(before) ? after.replace(/^ /, '') : after
    return { text: before + joined, caret: start }
  }
  const spaced = /^\s/.test(after) ? after : ` ${after}`
  return { text: before + insert + spaced, caret: start + insert.length + 1 }
}

/** The Skills a message pins: the /names in its text. */
export function pinnedSkills(text: string, skills: Skill[]) {
  const known = new Set(skills.map(({ name }) => name))
  const names = Array.from(text.matchAll(skillNames), ([, name]) => name)
  return [...new Set(names)].filter((name) => known.has(name))
}
