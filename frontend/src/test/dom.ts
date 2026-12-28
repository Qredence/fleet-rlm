// Import from a test file that opts in with `// @vitest-environment jsdom`.
// The rest of the suite keeps running in Node.
import { cleanup } from '@testing-library/react'
import { afterEach, vi } from 'vitest'

// jsdom does not implement layout, animations, resize observers, or media queries.
Element.prototype.scrollIntoView = vi.fn()
Element.prototype.getAnimations ??= () => []
globalThis.ResizeObserver ??= class {
  constructor(_callback: ResizeObserverCallback) {}
  observe() {}
  unobserve() {}
  disconnect() {}
}
window.matchMedia ??= (query: string) => ({
  matches: false,
  media: query,
  onchange: null,
  addEventListener() {},
  removeEventListener() {},
  addListener() {},
  removeListener() {},
  dispatchEvent: () => false,
})

afterEach(() => {
  cleanup()
})
