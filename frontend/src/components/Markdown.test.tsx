// @vitest-environment jsdom
import '@/test/dom'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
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

  it('renders display math and leaves dollar amounts as text', async () => {
    const { container } = render(<Markdown>{'$$\nx^2\n$$\n\nBetween $5 and $10'}</Markdown>)
    await waitFor(() => expect(container.querySelectorAll('[class*="katex-display"]')).toHaveLength(1))
    expect(container.textContent).toContain('Between $5 and $10')
  })

  it.each(['$$x^2$$', '```math\nx^2\n```'])('renders math that arrives in a later update: %j', async (formula) => {
    const { container, rerender } = render(<Markdown streaming>{'The area is'}</Markdown>)
    expect(container.querySelector('.katex')).toBeNull()
    rerender(<Markdown>{`The area is\n\n${formula}`}</Markdown>)
    await waitFor(() => expect(container.querySelector('.katex')).not.toBeNull())
  })

  it('shows code at once and colors it when the highlighter is ready', async () => {
    const { container } = render(<Markdown>{'```python\nx = 1\nreturn x\n```'}</Markdown>)
    const block = () => container.querySelector('[data-streamdown="code-block-body"]')
    await waitFor(() => expect(block()?.textContent).toContain('return x'))
    await waitFor(() => expect(block()?.querySelectorAll('[style*="--shiki-dark"]').length).toBeGreaterThan(1))
    expect(block()?.textContent).toContain('return x')
  })
})
