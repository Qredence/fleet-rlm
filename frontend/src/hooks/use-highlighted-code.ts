import { createElement, useEffect, useMemo, useState, type CSSProperties, type ReactNode } from 'react'
import type { HighlightResult } from 'streamdown/core'
import { codeHighlighter } from '@/lib/code-highlighter'

function renderTokens(tokens: HighlightResult['tokens'][number]) {
  return tokens.map(({ content, htmlStyle }, index) => createElement('span', {
    key: index,
    // Shiki sets the light color inline, where it would override the dark theme.
    style: { '--shiki-light': htmlStyle?.color, '--shiki-dark': htmlStyle?.['--shiki-dark'] } as CSSProperties,
    className: 'text-(--shiki-light) dark:text-(--shiki-dark)',
  }, content))
}

/** Returns one node per line. A line is plain text until its colors are ready. */
export function useHighlightedCode(value: string, language: string): ReactNode[] {
  // A trailing newline would render as an extra empty line.
  const code = value.endsWith('\n') ? value.slice(0, -1) : value
  const [tokens, setTokens] = useState<HighlightResult['tokens']>([])

  useEffect(() => {
    let current = true
    const show = (result: HighlightResult) => {
      if (current) setTokens(result.tokens)
    }
    const cached = codeHighlighter.highlight({ code, language, themes: codeHighlighter.getThemes() }, show)
    if (cached) show(cached)
    return () => { current = false }
  }, [code, language])

  return useMemo(() => code.split('\n').map((line, index) => {
    // While code streams, the tokens can be one update behind the text.
    const row = tokens[index]
    return row?.map(({ content }) => content).join('') === line ? renderTokens(row) : line
  }), [code, tokens])
}
