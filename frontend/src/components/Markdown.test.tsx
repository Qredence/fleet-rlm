// @vitest-environment jsdom
import '@/test/dom'
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { Markdown } from './Markdown'

describe('Markdown', () => {
  it('drops raw HTML instead of rendering it or showing it as text', () => {
    const { container } = render(
      <Markdown>{'Before <b data-x="1">kept words</b> after\n\n<details><summary>Hidden</summary></details>\n\nEnd'}</Markdown>,
    )
    expect(container.textContent).toContain('Before kept words after')
    expect(container.textContent).toContain('End')
    expect(container.textContent).not.toMatch(/[<>]|Hidden/)
    expect(container.querySelector('b, details')).toBeNull()
  })

  it('removes unsafe link targets', () => {
    render(<Markdown>{'[Run](javascript:alert(1)) and [Open](https://example.org/)'}</Markdown>)
    expect(screen.getByText('Run').getAttribute('href')).toBeNull()
    expect(screen.getByRole('link', { name: 'Open' }).getAttribute('href')).toBe('https://example.org/')
  })

  it('completes unfinished syntax only while text is arriving', () => {
    const view = render(<Markdown streaming>{'Some **bold'}</Markdown>)
    expect(view.container.textContent).toBe('Some bold')
    view.rerender(<Markdown>{'Some **bold'}</Markdown>)
    expect(view.container.textContent).toBe('Some **bold')
    view.rerender(<Markdown streaming>{'See [the docs](https://exam'}</Markdown>)
    expect(view.container.textContent).toBe('See the docs')
    expect(view.container.querySelector('a')).toBeNull()
  })

  it('moves focus to a footnote inside the same document', () => {
    const { container } = render(<Markdown>{'Claim[^1]\n\nMore text\n\n[^1]: The evidence'}</Markdown>)
    fireEvent.click(container.querySelector('sup a')!)
    expect(document.activeElement?.textContent).toContain('The evidence')
  })

  it('renders display math and leaves dollar amounts as text', () => {
    const { container } = render(<Markdown>{'$$\nx^2\n$$\n\nBetween $5 and $10'}</Markdown>)
    expect(container.querySelectorAll('[class*="katex-display"]')).toHaveLength(1)
    expect(container.textContent).toContain('Between $5 and $10')
  })
})
