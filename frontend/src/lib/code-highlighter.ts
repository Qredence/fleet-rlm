import type { CodeHighlighterPlugin } from 'streamdown/core'

let loaded: CodeHighlighterPlugin | undefined

/** Loads Shiki with the first code block. The package otherwise bundles it with every chat. */
export const codeHighlighter: CodeHighlighterPlugin = {
  name: 'shiki',
  type: 'code-highlighter',
  getThemes: () => ['github-light', 'github-dark'],
  // The interface requires these two, but Streamdown does not call them.
  getSupportedLanguages: () => [],
  supportsLanguage: () => true,
  highlight(options, callback) {
    if (loaded) return loaded.highlight(options, callback)
    void import('@streamdown/code').then(({ code }) => {
      loaded ??= code as CodeHighlighterPlugin
      const cached = loaded.highlight(options, callback)
      if (cached) callback?.(cached)
    }).catch(() => {
      // Code stays readable without colors.
    })
    return null
  },
}
