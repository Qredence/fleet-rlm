// @vitest-environment jsdom
import '@/test/dom'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Sheet } from 'read-excel-file/universal-single-thread'
import { DocxPreview } from './DocxPreview'
import { PptxPreview } from './PptxPreview'
import { XlsxPreview } from './XlsxPreview'

const readXlsxFileMock = vi.fn<(input: unknown) => Promise<Sheet[]>>()
const renderDocxAsyncMock = vi.fn<
  (data: unknown, bodyContainer: HTMLElement, styleContainer?: HTMLElement, options?: unknown) => Promise<void>
>()
const pptxState = {
  slideCount: 3,
  loadError: undefined as Error | undefined,
  loadFile: vi.fn<(input: unknown) => Promise<unknown>>(),
  renderSlide: vi.fn<(slideIndex: number, canvas: HTMLCanvasElement) => Promise<unknown>>(),
  getSlideCount: vi.fn<() => number>(),
  destroy: vi.fn<() => void>(),
}

vi.mock('read-excel-file/universal-single-thread', () => ({
  default: (input: unknown) => readXlsxFileMock(input),
}))

vi.mock('docx-preview', () => ({
  renderAsync: (
    data: unknown,
    bodyContainer: HTMLElement,
    styleContainer?: HTMLElement,
    options?: unknown,
  ) => renderDocxAsyncMock(data, bodyContainer, styleContainer, options),
}))

vi.mock('pptxviewjs', () => ({
  PPTXViewer: class MockPPTXViewer {
    loadFile(input: unknown) {
      return pptxState.loadFile(input)
    }
    renderSlide(slideIndex: number, canvas: HTMLCanvasElement) {
      return pptxState.renderSlide(slideIndex, canvas)
    }
    getSlideCount() {
      return pptxState.getSlideCount()
    }
    destroy() {
      pptxState.destroy()
    }
  },
}))

const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
const originalClientHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')

beforeEach(() => {
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get: () => 800 })
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 600 })
  readXlsxFileMock.mockReset()
  renderDocxAsyncMock.mockReset()
  pptxState.slideCount = 3
  pptxState.loadError = undefined
  pptxState.loadFile.mockReset().mockImplementation(async () => {
    if (pptxState.loadError) throw pptxState.loadError
  })
  pptxState.renderSlide.mockReset().mockImplementation(async (_slideIndex, canvas) => {
    canvas.style.width = '1280px'
    canvas.style.height = '720px'
  })
  pptxState.getSlideCount.mockReset().mockImplementation(() => pptxState.slideCount)
  pptxState.destroy.mockReset()
})

afterEach(() => {
  cleanup()
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', originalClientWidth)
  if (originalClientHeight) Object.defineProperty(HTMLElement.prototype, 'clientHeight', originalClientHeight)
})

describe('XlsxPreview', () => {
  it('renders multi-sheet tabs, Excel column labels past Z, formatting, search, and sorting', async () => {
    const user = userEvent.setup()
    const wideRow = Array.from({ length: 27 }, (_, index) => (index === 26 ? 'far-col' : `c${index}`))
    readXlsxFileMock.mockResolvedValue([
      {
        sheet: 'Inputs',
        data: [
          ['Alpha', 12, new Date('2026-04-01T00:00:00.000Z'), true],
          ['Gamma', 8, new Date('2026-04-02T13:30:00.000Z'), false],
          ['Beta', 20, null, null],
        ],
      },
      {
        sheet: 'Wide',
        data: [wideRow],
      },
      {
        sheet: 'Blank',
        data: [],
      },
    ])

    render(<XlsxPreview bytes={new Uint8Array([1, 2, 3])} />)

    expect(await screen.findByText('3 rows · 4 columns')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'A' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'D' })).toBeTruthy()
    expect(screen.getByText('2026-04-01')).toBeTruthy()
    expect(screen.getByText('2026-04-02T13:30:00.000Z')).toBeTruthy()
    expect(screen.getByText('TRUE')).toBeTruthy()
    expect(screen.getByText('FALSE')).toBeTruthy()

    await user.click(screen.getByRole('button', { name: 'B' }))
    const bodyRows = () => within(screen.getByRole('table')).getAllByRole('row').slice(1)
    expect(bodyRows().map((row) => within(row).getAllByRole('cell')[2]?.textContent)).toEqual([
      '8',
      '12',
      '20',
    ])

    const search = screen.getByRole('searchbox', { name: 'Filter rows' })
    await user.type(search, 'beta')
    expect(screen.getByText('1 of 3 rows · 4 columns')).toBeTruthy()
    expect(screen.getByText('Beta')).toBeTruthy()

    await user.clear(search)
    await user.type(search, 'missing-value')
    expect(screen.getByText('No matching rows.')).toBeTruthy()

    await user.click(screen.getByRole('tab', { name: 'Wide' }))
    expect(await screen.findByRole('button', { name: 'AA' })).toBeTruthy()
    expect(screen.getByText('far-col')).toBeTruthy()

    await user.click(screen.getByRole('tab', { name: 'Blank' }))
    expect(await screen.findByText('Blank: This sheet is empty.')).toBeTruthy()
  })

  it('shows an empty workbook message when no sheets exist', async () => {
    readXlsxFileMock.mockResolvedValue([])
    render(<XlsxPreview bytes={new Uint8Array([1])} />)

    expect(await screen.findByText('This workbook has no sheets.')).toBeTruthy()
  })

  it('shows an alert when workbook parsing fails', async () => {
    readXlsxFileMock.mockRejectedValue(new Error('Corrupt workbook'))
    render(<XlsxPreview bytes={new Uint8Array([1])} />)

    expect(await screen.findByText('Corrupt workbook')).toBeTruthy()
  })
})

describe('PptxPreview', () => {
  it('navigates slides via buttons and arrow keys and destroys viewer on unmount', async () => {
    const user = userEvent.setup()
    const { unmount } = render(<PptxPreview bytes={new Uint8Array([4, 5, 6])} />)

    expect(await screen.findByText('Slide 1 of 3')).toBeTruthy()
    await waitFor(() => expect(pptxState.renderSlide).toHaveBeenCalledWith(0, expect.any(HTMLCanvasElement)))
    const canvas = await screen.findByRole('img', { name: 'Slide 1' })
    expect(canvas.style.width).toBe('')
    expect(canvas.style.height).toBe('')
    expect((screen.getByRole('button', { name: 'Previous slide' }) as HTMLButtonElement).disabled).toBe(true)

    await user.click(screen.getByRole('button', { name: 'Next slide' }))
    expect(screen.getByText('Slide 2 of 3')).toBeTruthy()
    await waitFor(() => expect(pptxState.renderSlide).toHaveBeenCalledWith(1, expect.any(HTMLCanvasElement)))

    const region = screen.getByRole('region', { name: 'Presentation preview' })
    region.focus()
    await user.keyboard('{ArrowRight}')
    expect(screen.getByText('Slide 3 of 3')).toBeTruthy()
    expect((screen.getByRole('button', { name: 'Next slide' }) as HTMLButtonElement).disabled).toBe(true)

    await user.keyboard('{ArrowLeft}')
    expect(screen.getByText('Slide 2 of 3')).toBeTruthy()

    unmount()
    expect(pptxState.destroy).toHaveBeenCalledOnce()
  })

  it('shows an empty state when a deck has no slides', async () => {
    pptxState.slideCount = 0
    render(<PptxPreview bytes={new Uint8Array([4])} />)

    expect(await screen.findByText('This presentation has no slides.')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Next slide' })).toBeNull()
  })

  it('shows an alert when loading a presentation fails', async () => {
    pptxState.loadError = new Error('Invalid deck')
    render(<PptxPreview bytes={new Uint8Array([4])} />)

    expect(await screen.findByText('Invalid deck')).toBeTruthy()
  })

  it('serializes overlapping slide renders and preserves inline dimensions for the newer render', async () => {
    const user = userEvent.setup()
    const resolvers: Array<() => void> = []
    const events: string[] = []
    pptxState.renderSlide.mockImplementation((slideIndex, canvas) => {
      events.push(`start:${slideIndex}`)
      canvas.style.width = '1280px'
      canvas.style.height = '720px'
      return new Promise<void>((resolve) => {
        resolvers.push(() => {
          events.push(`end:${slideIndex}`)
          resolve()
        })
      })
    })

    render(<PptxPreview bytes={new Uint8Array([4, 5, 6])} />)
    await waitFor(() => expect(events).toEqual(['start:0']))

    const canvas = document.querySelector('canvas')!
    expect(canvas).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Next slide' }))

    // Slide 1 must wait for slide 0 to finish before calling renderSlide.
    expect(events).toEqual(['start:0'])
    resolvers[0]()
    await waitFor(() => expect(events).toEqual(['start:0', 'end:0', 'start:1']))
    expect(canvas.style.width).toBe('1280px')
    expect(canvas.style.height).toBe('720px')

    resolvers[1]()
    await waitFor(() => expect(canvas.hidden).toBe(false))
    expect(canvas.style.width).toBe('')
    expect(canvas.style.height).toBe('')
  })
})

function assertSanitizedShadow(shadow: ShadowRoot) {
  expect(shadow.querySelector('script')).toBeNull()
  expect(shadow.querySelector('iframe')).toBeNull()
  expect(shadow.querySelector('foreignObject')).toBeNull()
  expect(shadow.querySelector('p')?.getAttribute('onclick')).toBeNull()
  expect(shadow.querySelector('button')?.getAttribute('formaction')).toBeNull()
  expect(shadow.querySelector('#bad-svg')?.getAttribute('src')).toBeNull()
  expect(shadow.querySelector('#svg-bad')?.getAttribute('xlink:href')).toBeNull()
  expect(shadow.querySelector('#svg-img-bad')?.getAttribute('href')).toBeNull()
  expect(shadow.querySelector('#svg-img-ok')?.getAttribute('href')).toBe('data:image/png;base64,iVBORw0KGgo=')
  const injectedStyle = shadow.querySelector('.docx-preview-styles style')?.textContent ?? ''
  expect(injectedStyle).not.toContain('@import')
  expect(injectedStyle).not.toContain('expression(')
  expect(injectedStyle).not.toContain('https://evil.example/track.png')
  expect(injectedStyle).toContain('.ok')
  expect(shadow.querySelector('#bad')?.getAttribute('href')).toBeNull()
  expect(shadow.querySelector('#ext')?.getAttribute('target')).toBe('_blank')
  expect(shadow.querySelector('#ext')?.getAttribute('rel')).toBe('noopener noreferrer')
  expect(shadow.querySelector('#mail')?.getAttribute('href')).toBe('mailto:test@example.com')
  expect(shadow.querySelector('#hash')?.getAttribute('href')).toBe('#section')
}

describe('DocxPreview', () => {
  it('renders detached with altChunks disabled, sanitizes styles/SVG/attrs, and revokes blob URLs', async () => {
    const revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', Object.assign(class extends URL {}, { revokeObjectURL }))
    let bodyConnectedDuringRender: boolean | undefined
    let styleConnectedDuringRender: boolean | undefined
    let capturedOptions: Record<string, unknown> | undefined

    renderDocxAsyncMock.mockImplementation(async (_data, bodyContainer, styleContainer, options) => {
      bodyConnectedDuringRender = bodyContainer.isConnected
      styleConnectedDuringRender = styleContainer?.isConnected
      capturedOptions = options as Record<string, unknown>
      if (styleContainer) {
        styleContainer.innerHTML = [
          '<style>',
          '@import url("https://evil.example/x.css");',
          '.bad { background: url("https://evil.example/track.png"); color: expression(alert(1)); }',
          '.ok { font-family: "Demo"; }',
          '</style>',
          '<script>window.__styleXss = true</script>',
        ].join('')
      }
      bodyContainer.innerHTML = [
        '<section class="docx">',
        '<p onclick="alert(1)">Hello Word</p>',
        '<script>window.__xss = true</script>',
        '<iframe src="https://evil.example"></iframe>',
        '<form><button formaction="javascript:alert(1)">Go</button></form>',
        '<img id="bad-svg" src="data:image/svg+xml;base64,PHN2Zz4=" alt="bad" />',
        '<img id="blob-img" src="blob:https://app.test/123" alt="blob" />',
        '<svg xmlns="http://www.w3.org/2000/svg">',
        '<foreignObject><div>Bad</div></foreignObject>',
        '<a id="svg-bad" xlink:href="javascript:alert(1)">x</a>',
        '<image id="svg-img-bad" href="https://evil.example/a.png" />',
        '<image id="svg-img-ok" href="data:image/png;base64,iVBORw0KGgo=" />',
        '</svg>',
        '<a id="bad" href="javascript:alert(1)">Bad</a>',
        '<a id="ext" href="https://example.com">External</a>',
        '<a id="mail" href="mailto:test@example.com">Mail</a>',
        '<a id="hash" href="#section">Anchor</a>',
        '</section>',
      ].join('')
    })

    const { unmount } = render(<DocxPreview bytes={new Uint8Array([7, 8, 9])} />)
    const host = await waitFor(() => {
      const element = screen.getByRole('document', { name: 'Word document preview' })
      expect(element.hidden).toBe(false)
      return element
    })
    expect(bodyConnectedDuringRender).toBe(false)
    expect(styleConnectedDuringRender).toBe(false)
    expect(capturedOptions?.renderAltChunks).toBe(false)
    expect(capturedOptions?.useBase64URL).toBe(true)
    assertSanitizedShadow(host.shadowRoot!)

    unmount()
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:https://app.test/123')
    vi.unstubAllGlobals()
  })

  it('shows an alert when rendering a document fails', async () => {
    renderDocxAsyncMock.mockRejectedValue(new Error('Unreadable DOCX'))
    render(<DocxPreview bytes={new Uint8Array([7])} />)

    expect(await screen.findByText('Unreadable DOCX')).toBeTruthy()
  })
})
