import type { JSONContent } from '@tiptap/core'
import JSZip from 'jszip'
import { isMathElement, ommlNodeToLatex } from './docx-omml'
import { isSafeLinkHref } from './markdown-document'

const MAX_ZIP_ENTRIES = 500
const MAX_XML_BYTES = 20 * 1024 * 1024
const MAX_MEDIA_BYTES = 20 * 1024 * 1024
const MAX_TOTAL_BYTES = 20 * 1024 * 1024

const wordNs = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
const relsNs = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
const drawingBlipNs = 'http://schemas.openxmlformats.org/drawingml/2006/main'

const mediaMimeByExt: ReadonlyMap<string, string> = new Map([
  ['png', 'image/png'],
  ['jpg', 'image/jpeg'],
  ['jpeg', 'image/jpeg'],
  ['gif', 'image/gif'],
  ['webp', 'image/webp'],
])

interface DocxContext {
  zip: JSZip
  links: Map<string, string>
  mediaTargets: Map<string, string>
  mediaCache: Map<string, string>
  mediaBytesRead: { value: number }
  totalBytesRead: { value: number }
  numbering: Map<string, Map<number, 'bullet' | 'ordered'>>
}

interface ParsedParagraph {
  node: JSONContent
  list?: { kind: 'bullet' | 'ordered'; level: number }
  isCode?: boolean
}

function localName(node: Element): string {
  return node.localName || node.nodeName.split(':').at(-1) || ''
}

function childElements(parent: Element): Element[] {
  return Array.from(parent.children)
}

function findChild(parent: Element | undefined, name: string): Element | undefined {
  if (!parent) return undefined
  return childElements(parent).find((child) => localName(child) === name)
}

function wordAttr(element: Element | undefined, name: string): string | null {
  if (!element) return null
  return element.getAttribute(`w:${name}`) ?? element.getAttributeNS(wordNs, name) ?? element.getAttribute(name)
}

function parseXml(xml: string): Document {
  const parsed = new DOMParser().parseFromString(xml, 'application/xml')
  if (parsed.querySelector('parsererror')) throw new Error('Could not parse Word XML document.')
  return parsed
}

function concatChunks(chunks: Uint8Array[]): Uint8Array {
  let total = 0
  for (const chunk of chunks) total += chunk.byteLength
  const out = new Uint8Array(total)
  let offset = 0
  for (const chunk of chunks) {
    out.set(chunk, offset)
    offset += chunk.byteLength
  }
  return out
}

interface StreamingZipHelper {
  on(event: 'data', callback: (chunk: Uint8Array) => void): this
  on(event: 'error', callback: (error: Error) => void): this
  on(event: 'end', callback: () => void): this
  pause(): this
  resume(): this
  _worker?: { resume?: () => void }
}

type StreamingZipEntry = JSZip.JSZipObject & {
  internalStream(type: 'uint8array'): StreamingZipHelper
}

function readEntryBounded(
  entry: JSZip.JSZipObject,
  cap: number,
  used: { value: number },
  totalUsed: { value: number },
  capMessage: string,
): Promise<Uint8Array> {
  return new Promise((resolve, reject) => {
    const chunks: Uint8Array[] = []
    let settled = false
    let syncActive = false
    const stream = (entry as StreamingZipEntry).internalStream('uint8array')

    const fail = (error: Error) => {
      if (settled) return
      settled = true
      chunks.length = 0
      stream.pause()
      reject(error)
    }

    stream
      .on('data', (chunk: Uint8Array) => {
        if (settled) return
        used.value += chunk.byteLength
        totalUsed.value += chunk.byteLength
        const limitError =
          used.value > cap
            ? new Error(capMessage)
            : totalUsed.value > MAX_TOTAL_BYTES
              ? new Error('Word document decompressed size exceeds the 20 MB safety limit.')
              : null
        if (limitError) {
          fail(limitError)
          if (syncActive) throw limitError
          return
        }
        chunks.push(chunk)
      })
      .on('error', (error: Error) => fail(error))
      .on('end', () => {
        if (settled) return
        settled = true
        resolve(concatChunks(chunks))
      })

    const worker = stream._worker
    if (typeof worker?.resume === 'function') {
      try {
        syncActive = true
        worker.resume()
      } catch (error) {
        fail(error instanceof Error ? error : new Error(String(error)))
      } finally {
        syncActive = false
      }
      return
    }
    stream.resume()
  })
}

async function readXmlBounded(
  zip: JSZip,
  entryPath: string,
  xmlBytesUsed: { value: number },
  totalBytesUsed: { value: number },
): Promise<string | null> {
  const entry = zip.file(entryPath)
  if (!entry) return null
  const bytes = await readEntryBounded(
    entry,
    MAX_XML_BYTES,
    xmlBytesUsed,
    totalBytesUsed,
    'Word document XML exceeds the 20 MB safety limit.',
  )
  return new TextDecoder('utf-8').decode(bytes)
}

function normalizePosixPath(parts: string[]): string | null {
  const stack: string[] = []
  for (const part of parts) {
    if (!part || part === '.') continue
    if (part === '..') {
      if (stack.length === 0) return null
      stack.pop()
      continue
    }
    stack.push(part)
  }
  return stack.length > 0 ? stack.join('/') : null
}

function resolveMediaPath(target: string): string | null {
  if (!target || target.includes('\\')) return null
  if (target.startsWith('/')) return normalizePosixPath(target.slice(1).split('/'))
  const base = target.startsWith('word/') ? target.split('/') : ['word', ...target.split('/')]
  return normalizePosixPath(base)
}

function parseRelationships(xml: string | null) {
  const links = new Map<string, string>()
  const mediaTargets = new Map<string, string>()
  if (!xml) return { links, mediaTargets }
  const doc = parseXml(xml)
  for (const rel of Array.from(doc.getElementsByTagName('Relationship'))) {
    const id = rel.getAttribute('Id')
    const target = rel.getAttribute('Target')
    const type = rel.getAttribute('Type') ?? ''
    if (!id || !target) continue
    if (type.endsWith('/hyperlink') && isSafeLinkHref(target)) {
      links.set(id, target)
    } else if (type.endsWith('/image') && rel.getAttribute('TargetMode') !== 'External') {
      const resolved = resolveMediaPath(target)
      if (resolved) mediaTargets.set(id, resolved)
    }
  }
  return { links, mediaTargets }
}

function parseNumbering(xml: string | null): Map<string, Map<number, 'bullet' | 'ordered'>> {
  const result = new Map<string, Map<number, 'bullet' | 'ordered'>>()
  if (!xml) return result
  const doc = parseXml(xml)
  const abstractFormats = new Map<string, Map<number, 'bullet' | 'ordered'>>()
  for (const abs of childElements(doc.documentElement)) {
    if (localName(abs) !== 'abstractNum') continue
    const abstractId = wordAttr(abs, 'abstractNumId')
    if (!abstractId) continue
    const levels = new Map<number, 'bullet' | 'ordered'>()
    for (const lvl of childElements(abs)) {
      if (localName(lvl) !== 'lvl') continue
      const ilvl = Number(wordAttr(lvl, 'ilvl') ?? 0)
      const fmt = wordAttr(findChild(lvl, 'numFmt'), 'val') ?? 'bullet'
      levels.set(ilvl, fmt === 'bullet' || fmt === 'none' ? 'bullet' : 'ordered')
    }
    abstractFormats.set(abstractId, levels)
  }
  for (const num of childElements(doc.documentElement)) {
    if (localName(num) !== 'num') continue
    const numId = wordAttr(num, 'numId')
    const ref = wordAttr(findChild(num, 'abstractNumId'), 'val')
    const levels = ref ? abstractFormats.get(ref) : undefined
    if (numId && levels) result.set(numId, levels)
  }
  return result
}

function isMonospaceFont(name: string | null): boolean {
  if (!name) return false
  return /mono|consolas|courier|menlo|fira code|source code|jetbrains|inconsolata/i.test(name)
}

function hasToggleOn(rPr: Element | undefined, tag: string): boolean {
  const el = findChild(rPr, tag)
  if (!el) return false
  const val = wordAttr(el, 'val')
  return val !== '0' && val !== 'false' && val !== 'none'
}

function readRunMarks(run: Element, linkHref?: string): JSONContent['marks'] {
  const rPr = findChild(run, 'rPr')
  const rFonts = findChild(rPr, 'rFonts')
  const font = wordAttr(rFonts, 'ascii') ?? wordAttr(rFonts, 'cs') ?? wordAttr(rFonts, 'hAnsi')
  // @tiptap/extension-code sets excludes: '_', so code cannot coexist with other marks.
  if (isMonospaceFont(font)) return [{ type: 'code' }]
  const marks: NonNullable<JSONContent['marks']> = []
  if (hasToggleOn(rPr, 'b')) marks.push({ type: 'bold' })
  if (hasToggleOn(rPr, 'i')) marks.push({ type: 'italic' })
  if (hasToggleOn(rPr, 'u')) marks.push({ type: 'underline' })
  if (hasToggleOn(rPr, 'strike')) marks.push({ type: 'strike' })
  if (linkHref) marks.push({ type: 'link', attrs: { href: linkHref } })
  return marks.length > 0 ? marks : undefined
}

function bytesToBase64(bytes: Uint8Array): string {
  const chunkSize = 0x8000
  const parts: string[] = []
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    parts.push(String.fromCharCode(...bytes.subarray(offset, offset + chunkSize)))
  }
  return btoa(parts.join(''))
}

async function readImageNode(drawing: Element, ctx: DocxContext): Promise<JSONContent | null> {
  const blip = Array.from(drawing.getElementsByTagName('*')).find((el) => localName(el) === 'blip')
  const embedId = blip?.getAttribute('r:embed') ?? blip?.getAttributeNS(relsNs, 'embed')
  if (!embedId) return null
  const mediaPath = ctx.mediaTargets.get(embedId)
  if (!mediaPath) return null
  const ext = mediaPath.split('.').pop()?.toLowerCase() ?? ''
  const mime = mediaMimeByExt.get(ext)
  if (!mime) return null
  let dataUrl = ctx.mediaCache.get(mediaPath)
  if (!dataUrl) {
    const entry = ctx.zip.file(mediaPath)
    if (!entry) return null
    const bytes = await readEntryBounded(
      entry,
      MAX_MEDIA_BYTES,
      ctx.mediaBytesRead,
      ctx.totalBytesRead,
      'Word document embedded images exceed the 20 MB safety limit.',
    )
    dataUrl = `data:${mime};base64,${bytesToBase64(bytes)}`
    ctx.mediaCache.set(mediaPath, dataUrl)
  }
  const docPr = Array.from(drawing.getElementsByTagName('*')).find(
    (el) => localName(el) === 'docPr' && el.namespaceURI !== drawingBlipNs,
  )
  const alt = docPr?.getAttribute('descr') || docPr?.getAttribute('name') || undefined
  return { type: 'image', attrs: { src: dataUrl, alt } }
}

async function readRunContent(run: Element, ctx: DocxContext, linkHref?: string): Promise<JSONContent[]> {
  const marks = readRunMarks(run, linkHref)
  const nodes: JSONContent[] = []
  for (const child of childElements(run)) {
    const tag = localName(child)
    if (tag === 't') {
      const text = child.textContent ?? ''
      if (text) nodes.push(marks ? { type: 'text', text, marks } : { type: 'text', text })
    } else if (tag === 'tab') {
      nodes.push(marks ? { type: 'text', text: '\t', marks } : { type: 'text', text: '\t' })
    } else if (tag === 'br') {
      nodes.push({ type: 'hardBreak' })
    } else if (tag === 'drawing') {
      const img = await readImageNode(child, ctx)
      if (img) nodes.push(img)
    }
  }
  return nodes
}

function resolveHyperlinkHref(element: Element, ctx: DocxContext): string | undefined {
  const relId = element.getAttribute('r:id') ?? element.getAttributeNS(relsNs, 'id')
  if (relId) return ctx.links.get(relId)
  const anchor = wordAttr(element, 'anchor')
  if (anchor && isSafeLinkHref(`#${anchor}`)) return `#${anchor}`
  return undefined
}

async function readInlineChildren(
  parent: Element,
  ctx: DocxContext,
  linkHref?: string,
): Promise<JSONContent[]> {
  const content: JSONContent[] = []
  for (const child of childElements(parent)) {
    const tag = localName(child)
    if (tag === 'r') {
      content.push(...(await readRunContent(child, ctx, linkHref)))
    } else if (tag === 'hyperlink') {
      const href = resolveHyperlinkHref(child, ctx) ?? linkHref
      content.push(...(await readInlineChildren(child, ctx, href)))
    } else if (tag === 'ins' || tag === 'fldSimple') {
      content.push(...(await readInlineChildren(child, ctx, linkHref)))
    } else if (tag === 'sdt') {
      const sdtContent = findChild(child, 'sdtContent')
      if (sdtContent) content.push(...(await readInlineChildren(sdtContent, ctx, linkHref)))
    } else if (isMathElement(child)) {
      const latex = ommlNodeToLatex(child).trim()
      if (latex) content.push({ type: 'inlineMath', attrs: { latex } })
    }
  }
  return content
}

function headingLevelForStyle(styleId: string | null): number | null {
  if (!styleId) return null
  if (/^title$/i.test(styleId)) return 1
  if (/^subtitle$/i.test(styleId)) return 2
  const match = /^heading\s*([1-6])$/i.exec(styleId)
  return match ? Number(match[1]) : null
}

function listInfoForParagraph(pPr: Element | undefined, ctx: DocxContext) {
  const numPr = findChild(pPr, 'numPr')
  if (!numPr) return undefined
  const numId = wordAttr(findChild(numPr, 'numId'), 'val')
  const level = Number(wordAttr(findChild(numPr, 'ilvl'), 'val') ?? 0)
  const kind = (numId && ctx.numbering.get(numId)?.get(level)) || 'bullet'
  return { kind, level: Number.isFinite(level) ? level : 0 }
}

function isShadedCodeParagraph(pPr: Element | undefined, content: JSONContent[]): boolean {
  const styleId = wordAttr(findChild(pPr, 'pStyle'), 'val') ?? ''
  if (/^code/i.test(styleId)) return true
  const shd = findChild(pPr, 'shd')
  const fill = wordAttr(shd, 'fill')
  const hasShade = Boolean(fill && fill.toLowerCase() !== 'auto' && fill.toLowerCase() !== 'ffffff')
  if (!hasShade || content.length === 0) return false
  return content.every((node) => {
    if (node.type === 'hardBreak') return true
    return node.type === 'text' && Boolean(node.marks?.some((mark) => mark.type === 'code'))
  })
}

async function parseParagraph(element: Element, ctx: DocxContext): Promise<ParsedParagraph> {
  const pPr = findChild(element, 'pPr')
  const styleId = wordAttr(findChild(pPr, 'pStyle'), 'val')
  const children = childElements(element).filter((child) => isMathElement(child))
  const nonMath = childElements(element).filter(
    (child) => localName(child) === 'r' || localName(child) === 'hyperlink',
  )
  if (children.length === 1 && nonMath.length === 0) {
    const latex = ommlNodeToLatex(children[0]).trim()
    if (latex) return { node: { type: 'blockMath', attrs: { latex } } }
  }

  const content = await readInlineChildren(element, ctx)
  const headingLevel = headingLevelForStyle(styleId)
  if (headingLevel !== null) {
    return { node: { type: 'heading', attrs: { level: headingLevel }, content } }
  }
  const list = listInfoForParagraph(pPr, ctx)
  if (list) {
    return { node: { type: 'paragraph', content }, list }
  }
  if (styleId && /quote/i.test(styleId)) {
    return { node: { type: 'blockquote', content: [{ type: 'paragraph', content }] } }
  }
  const isCode = isShadedCodeParagraph(pPr, content)
  return { node: content.length > 0 ? { type: 'paragraph', content } : { type: 'paragraph' }, isCode }
}

function paragraphPlainText(node: JSONContent): string {
  return (node.content ?? [])
    .map((child) => (child.type === 'hardBreak' ? '\n' : (child.text ?? '')))
    .join('')
}

interface PendingListItem {
  node: JSONContent
  kind: 'bullet' | 'ordered'
  level: number
}

interface ListStackEntry {
  list: JSONContent
  kind: 'bullet' | 'ordered'
  level: number
}

function makeListNode(kind: 'bullet' | 'ordered'): JSONContent {
  return { type: kind === 'ordered' ? 'orderedList' : 'bulletList', content: [] }
}

function flushPendingList(target: JSONContent[], items: PendingListItem[]) {
  if (items.length === 0) return
  let stack: ListStackEntry[] = []

  const startRoot = (item: PendingListItem) => {
    const root = makeListNode(item.kind)
    target.push(root)
    stack = [{ list: root, kind: item.kind, level: item.level }]
  }

  for (const item of items) {
    while (stack.length > 1 && stack[stack.length - 1].level > item.level) stack.pop()
    const current = stack[stack.length - 1]
    if (!current) {
      startRoot(item)
    } else if (item.level === current.level && item.kind !== current.kind) {
      if (stack.length === 1) {
        startRoot(item)
      } else {
        stack.pop()
        const parentList = stack[stack.length - 1].list
        const parentItem = parentList.content?.[parentList.content.length - 1]
        const sibling = makeListNode(item.kind)
        if (parentItem) parentItem.content = [...(parentItem.content ?? []), sibling]
        stack.push({ list: sibling, kind: item.kind, level: item.level })
      }
    } else if (item.level > current.level && current.list.content?.length) {
      const parentItem = current.list.content[current.list.content.length - 1]
      const nested = makeListNode(item.kind)
      parentItem.content = [...(parentItem.content ?? []), nested]
      stack.push({ list: nested, kind: item.kind, level: item.level })
    }
    stack[stack.length - 1].list.content!.push({ type: 'listItem', content: [item.node] })
  }
  items.length = 0
}

function flattenBlockElements(elements: Element[]): Element[] {
  const out: Element[] = []
  for (const element of elements) {
    const tag = localName(element)
    if (tag === 'sdt') {
      const sdtContent = findChild(element, 'sdtContent')
      if (sdtContent) out.push(...flattenBlockElements(childElements(sdtContent)))
    } else if (tag === 'ins') {
      out.push(...flattenBlockElements(childElements(element)))
    } else {
      out.push(element)
    }
  }
  return out
}

function flushCodeBuffer(target: JSONContent[], lines: string[]) {
  if (lines.length === 0) return
  const text = lines.join('\n')
  target.push({
    type: 'codeBlock',
    content: text ? [{ type: 'text', text }] : undefined,
  })
  lines.length = 0
}

async function parseBlocks(elements: Element[], ctx: DocxContext): Promise<JSONContent[]> {
  const blocks: JSONContent[] = []
  const pendingList: PendingListItem[] = []
  const codeLines: string[] = []

  for (const element of flattenBlockElements(elements)) {
    const tag = localName(element)
    if (tag === 'p') {
      const parsed = await parseParagraph(element, ctx)
      if (parsed.list) {
        flushCodeBuffer(blocks, codeLines)
        pendingList.push({ node: parsed.node, kind: parsed.list.kind, level: parsed.list.level })
      } else if (parsed.isCode) {
        flushPendingList(blocks, pendingList)
        codeLines.push(paragraphPlainText(parsed.node))
      } else {
        flushPendingList(blocks, pendingList)
        flushCodeBuffer(blocks, codeLines)
        blocks.push(parsed.node)
      }
    } else if (tag === 'tbl') {
      flushPendingList(blocks, pendingList)
      flushCodeBuffer(blocks, codeLines)
      blocks.push(await parseTable(element, ctx))
    } else if (isMathElement(element)) {
      flushPendingList(blocks, pendingList)
      flushCodeBuffer(blocks, codeLines)
      const latex = ommlNodeToLatex(element).trim()
      if (latex) blocks.push({ type: 'blockMath', attrs: { latex } })
    }
  }
  flushPendingList(blocks, pendingList)
  flushCodeBuffer(blocks, codeLines)
  return blocks
}

async function parseTable(table: Element, ctx: DocxContext): Promise<JSONContent> {
  const rowElements = childElements(table).filter((child) => localName(child) === 'tr')
  const rows: JSONContent[] = []
  const rowSpanTrack = new Map<number, JSONContent>()

  for (let rowIndex = 0; rowIndex < rowElements.length; rowIndex++) {
    const rowEl = rowElements[rowIndex]
    const isHeaderRow = rowIndex === 0 && Boolean(findChild(findChild(rowEl, 'trPr'), 'tblHeader'))
    const cells: JSONContent[] = []
    let colCursor = 0
    for (const tc of childElements(rowEl).filter((child) => localName(child) === 'tc')) {
      const tcPr = findChild(tc, 'tcPr')
      const colspan = Number(wordAttr(findChild(tcPr, 'gridSpan'), 'val') ?? 1)
      const vMerge = findChild(tcPr, 'vMerge')
      const mergeVal = vMerge ? (wordAttr(vMerge, 'val') ?? 'continue') : null
      if (mergeVal === 'continue' && rowSpanTrack.has(colCursor)) {
        const anchor = rowSpanTrack.get(colCursor)!
        anchor.attrs = { ...anchor.attrs, rowspan: Number(anchor.attrs?.rowspan ?? 1) + 1 }
        colCursor += colspan
        continue
      }
      const cellBlocks = await parseBlocks(childElements(tc), ctx)
      const cellNode: JSONContent = {
        type: isHeaderRow ? 'tableHeader' : 'tableCell',
        attrs: { colspan, rowspan: 1 },
        content: cellBlocks.length > 0 ? cellBlocks : [{ type: 'paragraph' }],
      }
      if (mergeVal === 'restart') rowSpanTrack.set(colCursor, cellNode)
      else rowSpanTrack.delete(colCursor)
      cells.push(cellNode)
      colCursor += colspan
    }
    if (cells.length > 0) rows.push({ type: 'tableRow', content: cells })
  }
  return { type: 'table', content: rows }
}

export async function docxBytesToTiptap(bytes: Uint8Array): Promise<JSONContent> {
  const zip = await JSZip.loadAsync(bytes)
  const entryCount = Object.keys(zip.files).length
  if (entryCount > MAX_ZIP_ENTRIES) {
    throw new Error('Word document archive exceeds the 500-entry safety limit.')
  }
  const xmlBudget = { value: 0 }
  const totalBudget = { value: 0 }
  const documentXml = await readXmlBounded(zip, 'word/document.xml', xmlBudget, totalBudget)
  if (!documentXml) throw new Error('Invalid Word document: missing word/document.xml.')
  const relsXml = await readXmlBounded(zip, 'word/_rels/document.xml.rels', xmlBudget, totalBudget)
  const numberingXml = await readXmlBounded(zip, 'word/numbering.xml', xmlBudget, totalBudget)

  const { links, mediaTargets } = parseRelationships(relsXml)
  const ctx: DocxContext = {
    zip,
    links,
    mediaTargets,
    mediaCache: new Map(),
    mediaBytesRead: { value: 0 },
    totalBytesRead: totalBudget,
    numbering: parseNumbering(numberingXml),
  }
  const doc = parseXml(documentXml)
  const body = Array.from(doc.getElementsByTagName('*')).find((el) => localName(el) === 'body')
  const content = body ? await parseBlocks(childElements(body), ctx) : []
  return {
    type: 'doc',
    content: content.length > 0 ? content : [{ type: 'paragraph' }],
  }
}
