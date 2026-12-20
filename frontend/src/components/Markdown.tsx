import { cjk } from '@streamdown/cjk'
import { code } from '@streamdown/code'
import { math } from '@streamdown/math'
import type { DiagramPlugin } from '@streamdown/mermaid'
import 'katex/dist/katex.min.css'
import type { ComponentProps, ComponentType } from 'react'
import { defaultRehypePlugins, defaultRemarkPlugins, Streamdown, type ExtraProps } from 'streamdown/core'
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
const plugins = { cjk, code, math, mermaid }
const remarkPlugins = [...Object.values(defaultRemarkPlugins), () => dropHtml]
// Streamdown's default `harden` step blocks workspace paths such as `artifacts/report.csv`.
const rehypePlugins = [defaultRehypePlugins.sanitize, defaultRehypePlugins.undoubleClobberPrefix]
// The zoom buttons cover small diagrams and capture the wheel, which stops the chat from scrolling.
const controls = { mermaid: { panZoom: false } }
const remend = { linkMode: 'text-only' } as const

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
        controls={controls} plugins={plugins} rehypePlugins={rehypePlugins} remarkPlugins={remarkPlugins} remend={remend} unwrapDisallowed>
        {children}
      </Streamdown>
    </div>
  )
}
