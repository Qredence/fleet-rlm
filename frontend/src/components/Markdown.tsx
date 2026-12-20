import { cjk } from '@streamdown/cjk'
import type { DiagramPlugin } from '@streamdown/mermaid'
import { useEffect, useState, type ComponentProps, type ComponentType } from 'react'
import { defaultRehypePlugins, defaultRemarkPlugins, Streamdown, type ExtraProps, type PluginConfig } from 'streamdown/core'
import { codeHighlighter } from '@/lib/code-highlighter'
import { followMarkdownFragment } from '@/lib/markdown-fragments'

interface MarkdownNode {
  type: string
  children?: MarkdownNode[]
}

/** Streamdown ignores `skipHtml` here and would show raw HTML as text, so remove it from the tree. */
function dropHtml(node: MarkdownNode) {
  if (!node.children) return
  node.children = node.children.filter((child) => child.type !== 'html')
  node.children.forEach(dropHtml)
}

/** Loads Mermaid with the first diagram. The package otherwise bundles all of it with the chat. */
const mermaid: DiagramPlugin = {
  name: 'mermaid',
  type: 'diagram',
  language: 'mermaid',
  getMermaid: (config) => ({
    // The plugin below initializes Mermaid for each render.
    initialize() {},
    async render(id, source) {
      const plugin = await import('@streamdown/mermaid')
      const theme = document.documentElement.classList.contains('dark') ? 'dark' : 'default'
      return plugin.mermaid.getMermaid({ theme, ...config }).render(id, source)
    },
  }),
}

// Constants keep their identity between renders, so finished blocks stay memoized.
const plugins: PluginConfig = { cjk, code: codeHighlighter, mermaid }
let mathPlugins: PluginConfig | undefined
const remarkPlugins = [...Object.values(defaultRemarkPlugins), () => dropHtml]
// Streamdown's default `harden` step blocks workspace paths such as `artifacts/report.csv`.
const rehypePlugins = [defaultRehypePlugins.sanitize, defaultRehypePlugins.undoubleClobberPrefix]
// The zoom buttons cover small diagrams and capture the wheel, which stops the chat from scrolling.
const controls = { mermaid: { panZoom: false } }
const remend = { linkMode: 'text-only' } as const

/** Adds KaTeX once the text contains display math or a `math` fence. Until then, the source shows. */
function usePlugins(text: string) {
  const needsMath = /\$\$|(`{3}|~{3})[ \t]*math\b/.test(text)
  const [loaded, setLoaded] = useState(mathPlugins)
  useEffect(() => {
    if (!needsMath || loaded) return
    let current = true
    void Promise.all([import('@streamdown/math'), import('katex/dist/katex.min.css')]).then(([{ math }]) => {
      mathPlugins ??= { ...plugins, math }
      if (current) setLoaded(mathPlugins)
    }).catch(() => {
      // The formula source stays readable.
    })
    return () => { current = false }
  }, [needsMath, loaded])
  return needsMath && loaded ? loaded : plugins
}

type MarkdownLinkProps = ComponentProps<'a'> & ExtraProps

/** Replaces Streamdown's link, a button that asks for confirmation and cannot follow `#` fragments. */
function PlainLink({ node: _node, ...props }: MarkdownLinkProps) {
  return <a {...props} />
}

/** Keeps descriptions readable without loading resources from message content. */
function ImageDescription({ alt }: ComponentProps<'img'> & ExtraProps) {
  return alt || null
}

export function Markdown({ children, link = PlainLink, streaming = false, ...props }: {
  children: string
  /** Declare it outside render, or finished blocks render again on every update. */
  link?: ComponentType<MarkdownLinkProps>
  disallowedElements?: readonly string[]
  /** Use `static` for a complete document. */
  mode?: 'static' | 'streaming'
  /** More text is still arriving. */
  streaming?: boolean
}) {
  return (
    <div className="min-w-0 text-sm leading-relaxed wrap-break-word [&_a]:font-medium [&_a]:text-primary [&_a]:underline [&_a]:underline-offset-4"
      onClick={followMarkdownFragment}>
      <Streamdown {...props} components={{ a: link, img: ImageDescription }} isAnimating={streaming} parseIncompleteMarkdown={streaming}
        controls={controls} plugins={usePlugins(children)} rehypePlugins={rehypePlugins} remarkPlugins={remarkPlugins} remend={remend} unwrapDisallowed>
        {children}
      </Streamdown>
    </div>
  )
}
