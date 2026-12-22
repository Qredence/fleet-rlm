/** Helpers for preserving YAML frontmatter and CSP-safe image handling around Markdown editing. */

const frontmatterPattern = /^(---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$))/

export interface SplitMarkdown {
  frontmatter: string
  body: string
}

export function splitFrontmatter(raw: string): SplitMarkdown {
  const match = frontmatterPattern.exec(raw)
  if (!match) return { frontmatter: '', body: raw }
  return {
    frontmatter: match[1],
    body: raw.slice(match[1].length),
  }
}

export function joinFrontmatter(frontmatter: string, body: string): string {
  if (!frontmatter) return body
  if (frontmatter.endsWith('\n') || !body) return frontmatter + body
  return `${frontmatter}\n${body}`
}

/**
 * Matches Fleet's CSP (`img-src 'self' blob: data:`) while excluding SVG data URIs
 * so untrusted documents cannot embed active SVG content.
 */
export function isCspSafeImageSrc(src: string | null | undefined): boolean {
  if (!src) return false
  const trimmed = src.trim()
  if (trimmed.startsWith('blob:')) return true
  if (/^data:image\/(?:png|jpe?g|gif|webp|avif|bmp);base64,/i.test(trimmed)) return true
  if (trimmed.startsWith('/') && !trimmed.startsWith('//')) return true
  return false
}

const allowedLinkSchemes = /^(?:https?:|mailto:|#)/i

export function isSafeLinkHref(href: string | null | undefined): boolean {
  if (!href) return false
  return allowedLinkSchemes.test(href.trim())
}
