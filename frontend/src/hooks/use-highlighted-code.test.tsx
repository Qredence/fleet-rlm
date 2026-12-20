// @vitest-environment jsdom
import '@/test/dom'
import { render, waitFor } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { useHighlightedCode } from './use-highlighted-code'

function Source({ code }: { code: string }) {
  return useHighlightedCode(code, 'python').map((line, index) => <p key={index}>{line}</p>)
}

describe('useHighlightedCode', () => {
  it('keeps the text complete while colors load and while code streams', async () => {
    const { container, rerender } = render(<Source code={'def f():\n'} />)
    const lines = () => [...container.querySelectorAll('p')].map((line) => line.textContent)
    const colored = () => container.querySelectorAll('p:has(span[style*="--shiki-dark"])')
    expect(lines()).toEqual(['def f():'])
    expect(colored()).toHaveLength(0)
    await waitFor(() => expect(colored()).toHaveLength(1))

    rerender(<Source code={'def f():\n    return 1\n'} />)
    expect(lines()).toEqual(['def f():', '    return 1'])
    expect(colored().length).toBeGreaterThan(0)
    await waitFor(() => expect(colored()).toHaveLength(2))
    expect(lines()).toEqual(['def f():', '    return 1'])
  })
})
