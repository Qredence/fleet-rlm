import { describe, expect, it } from 'vitest'
import { isCspSafeImageSrc, isSafeLinkHref, joinFrontmatter, splitFrontmatter } from './markdown-document'

describe('markdown-document', () => {
  it('splits and rejoins YAML frontmatter verbatim', () => {
    const raw = '---\ntitle: Quarterly Brief\ntags: [ops, q4]\n---\n# Heading\n\nBody text.'
    const split = splitFrontmatter(raw)
    expect(split.frontmatter).toBe('---\ntitle: Quarterly Brief\ntags: [ops, q4]\n---\n')
    expect(split.body).toBe('# Heading\n\nBody text.')
    expect(joinFrontmatter(split.frontmatter, split.body)).toBe(raw)
  })

  it('leaves markdown without leading frontmatter untouched', () => {
    const raw = '# Title\n\n---\n\nAfter rule.'
    const split = splitFrontmatter(raw)
    expect(split.frontmatter).toBe('')
    expect(split.body).toBe(raw)
    expect(joinFrontmatter(split.frontmatter, split.body)).toBe(raw)
  })

  it('allows only CSP-safe non-SVG image sources', () => {
    expect(isCspSafeImageSrc('data:image/png;base64,iVBORw0KGgo=')).toBe(true)
    expect(isCspSafeImageSrc('blob:http://localhost:5173/123')).toBe(true)
    expect(isCspSafeImageSrc('/local/asset.png')).toBe(true)
    expect(isCspSafeImageSrc('data:image/svg+xml;base64,PHN2Zz4=')).toBe(false)
    expect(isCspSafeImageSrc('https://remote.example/pic.png')).toBe(false)
    expect(isCspSafeImageSrc('//remote.example/pic.png')).toBe(false)
    expect(isCspSafeImageSrc('javascript:alert(1)')).toBe(false)
  })

  it('allows only safe link schemes', () => {
    expect(isSafeLinkHref('https://example.com')).toBe(true)
    expect(isSafeLinkHref('http://example.com')).toBe(true)
    expect(isSafeLinkHref('mailto:user@example.com')).toBe(true)
    expect(isSafeLinkHref('#section-1')).toBe(true)
    expect(isSafeLinkHref('javascript:alert(1)')).toBe(false)
    expect(isSafeLinkHref('data:text/html,<script>')).toBe(false)
  })
})
