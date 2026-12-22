import type { JSONContent } from '@tiptap/core'
import {
  BorderStyle,
  Document,
  ExternalHyperlink,
  HeadingLevel,
  ImageRun,
  InternalHyperlink,
  Math as DocxMath,
  MathRun,
  Packer,
  Paragraph,
  ShadingType,
  Table,
  TableCell,
  TableRow,
  TextRun,
  WidthType,
  type INumberingOptions,
} from 'docx'
import JSZip from 'jszip'
import { isSafeLinkHref } from './markdown-document'

const headingLevels = [
  HeadingLevel.HEADING_1,
  HeadingLevel.HEADING_2,
  HeadingLevel.HEADING_3,
  HeadingLevel.HEADING_4,
  HeadingLevel.HEADING_5,
  HeadingLevel.HEADING_6,
] as const

const cellBorder = { style: BorderStyle.SINGLE, size: 4, color: 'D4D4D8' }
const tableBorders = {
  top: cellBorder,
  bottom: cellBorder,
  left: cellBorder,
  right: cellBorder,
  insideHorizontal: cellBorder,
  insideVertical: cellBorder,
}
const quoteBorder = { left: { style: BorderStyle.SINGLE, size: 12, color: 'A1A1AA', space: 8 } }

const MAX_IMAGE_WIDTH = 480
const MAX_IMAGE_HEIGHT = 640
const FALLBACK_WIDTH = 420
const FALLBACK_HEIGHT = 260
const ORDERED_LEVELS = [0, 1, 2, 3, 4, 5, 6, 7, 8] as const

type RasterType = 'png' | 'jpg' | 'gif' | 'bmp'
type SupportedImageType = RasterType | 'webp' | 'avif'
type DocxChild = Paragraph | Table
type InlineChild = TextRun | ExternalHyperlink | InternalHyperlink | ImageRun | DocxMath
type NumberingConfig = INumberingOptions['config'][number]

interface RawWebpReplacement {
  placeholderBytes: Uint8Array
  webpBytes: Uint8Array
}

interface PreparedImage {
  type: RasterType
  data: Uint8Array
  width: number
  height: number
  webpReplacement?: RawWebpReplacement
}

interface BuildContext {
  orderedConfigs: NumberingConfig[]
  nextOrderedId: { value: number }
  quoteDepth: number
  images: ReadonlyMap<string, PreparedImage>
}

// 1x1 transparent PNG used as a structural carrier when raw WebP must be patched directly into OOXML media.
const transparentPngBase64 =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='

function base64ToBytes(encoded: string): Uint8Array | null {
  try {
    const binary = atob(encoded.replace(/\s+/g, ''))
    const bytes = new Uint8Array(binary.length)
    for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index)
    return bytes
  } catch {
    return null
  }
}

function decodeDataUrl(src: string): { type: SupportedImageType; data: Uint8Array } | null {
  const match = /^data:image\/(png|jpe?g|gif|bmp|webp|avif);base64,([A-Za-z0-9+/=\s]+)$/i.exec(src.trim())
  if (!match) return null
  const rawType = match[1].toLowerCase()
  const type: SupportedImageType = rawType === 'jpeg' ? 'jpg' : (rawType as SupportedImageType)
  const data = base64ToBytes(match[2])
  return data ? { type, data } : null
}

function readU16BE(bytes: Uint8Array, offset: number): number {
  return (bytes[offset] << 8) | bytes[offset + 1]
}

function readU16LE(bytes: Uint8Array, offset: number): number {
  return bytes[offset] | (bytes[offset + 1] << 8)
}

function readU24LE(bytes: Uint8Array, offset: number): number {
  return bytes[offset] | (bytes[offset + 1] << 8) | (bytes[offset + 2] << 16)
}

function readU32BE(bytes: Uint8Array, offset: number): number {
  return ((bytes[offset] << 24) | (bytes[offset + 1] << 16) | (bytes[offset + 2] << 8) | bytes[offset + 3]) >>> 0
}

function readI32LE(bytes: Uint8Array, offset: number): number {
  return bytes[offset] | (bytes[offset + 1] << 8) | (bytes[offset + 2] << 16) | (bytes[offset + 3] << 24)
}

function jpegDimensions(bytes: Uint8Array): { width: number; height: number } | null {
  let offset = 2
  while (offset + 9 < bytes.length) {
    if (bytes[offset] !== 0xff) break
    const marker = bytes[offset + 1]
    if (marker === 0xc0 || marker === 0xc1 || marker === 0xc2) {
      return { height: readU16BE(bytes, offset + 5), width: readU16BE(bytes, offset + 7) }
    }
    const len = readU16BE(bytes, offset + 2)
    if (len < 2) break
    offset += 2 + len
  }
  return null
}

function webpDimensions(bytes: Uint8Array): { width: number; height: number } | null {
  if (bytes.length < 30) return null
  const chunk = String.fromCharCode(bytes[12], bytes[13], bytes[14], bytes[15])
  if (chunk === 'VP8X') {
    return { width: readU24LE(bytes, 24) + 1, height: readU24LE(bytes, 27) + 1 }
  }
  if (chunk === 'VP8L' && bytes.length >= 25) {
    const bits = bytes[21] | (bytes[22] << 8) | (bytes[23] << 16) | (bytes[24] << 24)
    return { width: (bits & 0x3fff) + 1, height: ((bits >> 14) & 0x3fff) + 1 }
  }
  if (chunk === 'VP8 ' && bytes.length >= 30) {
    return { width: readU16LE(bytes, 26) & 0x3fff, height: readU16LE(bytes, 28) & 0x3fff }
  }
  return null
}

function readImageDimensions(type: SupportedImageType, bytes: Uint8Array): { width: number; height: number } | null {
  if (type === 'png' && bytes.length >= 24) {
    return { width: readU32BE(bytes, 16), height: readU32BE(bytes, 20) }
  }
  if (type === 'gif' && bytes.length >= 10) {
    return { width: readU16LE(bytes, 6), height: readU16LE(bytes, 8) }
  }
  if (type === 'bmp' && bytes.length >= 26) {
    return { width: Math.abs(readI32LE(bytes, 18)), height: Math.abs(readI32LE(bytes, 22)) }
  }
  if (type === 'jpg') return jpegDimensions(bytes)
  if (type === 'webp') return webpDimensions(bytes)
  return null
}

function fitTransformation(dims: { width: number; height: number } | null): { width: number; height: number } {
  if (!dims || dims.width <= 0 || dims.height <= 0) {
    return { width: FALLBACK_WIDTH, height: FALLBACK_HEIGHT }
  }
  const scale = Math.min(1, MAX_IMAGE_WIDTH / dims.width, MAX_IMAGE_HEIGHT / dims.height)
  return {
    width: Math.max(1, Math.round(dims.width * scale)),
    height: Math.max(1, Math.round(dims.height * scale)),
  }
}

async function transcodeToPng(src: string): Promise<{ data: Uint8Array; width: number; height: number } | null> {
  if (typeof Image === 'undefined' || typeof document === 'undefined') return null
  const probe = document.createElement('canvas')
  if (typeof probe.getContext !== 'function') return null
  try {
    if (!probe.getContext('2d')) return null
  } catch {
    return null
  }
  return new Promise((resolve) => {
    let settled = false
    const finish = (result: { data: Uint8Array; width: number; height: number } | null) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(result)
    }
    const timer = setTimeout(() => finish(null), 1000)
    const img = new Image()
    img.onload = () => {
      try {
        const canvas = document.createElement('canvas')
        canvas.width = img.naturalWidth || 1
        canvas.height = img.naturalHeight || 1
        const ctx = canvas.getContext('2d')
        if (!ctx) {
          finish(null)
          return
        }
        ctx.drawImage(img, 0, 0)
        const encoded = canvas.toDataURL('image/png').split(',')[1]
        const data = encoded ? base64ToBytes(encoded) : null
        finish(data ? { data, width: canvas.width, height: canvas.height } : null)
      } catch {
        finish(null)
      }
    }
    img.onerror = () => finish(null)
    img.src = src
  })
}

function makeUniquePlaceholderPng(index: number): Uint8Array {
  const base = base64ToBytes(transparentPngBase64)!
  const tag = new TextEncoder().encode(`fleet-webp-${index}`)
  const chunk = new Uint8Array(12 + tag.length)
  const view = new DataView(chunk.buffer)
  view.setUint32(0, tag.length, false)
  chunk.set([0x74, 0x45, 0x58, 0x74], 4) // tEXt
  chunk.set(tag, 8)
  const insertAt = base.length - 12 // before IEND
  const out = new Uint8Array(base.length + chunk.length)
  out.set(base.subarray(0, insertAt), 0)
  out.set(chunk, insertAt)
  out.set(base.subarray(insertAt), insertAt + chunk.length)
  return out
}

function collectImageSrcs(node: JSONContent, target: Set<string>) {
  if (node.type === 'image' && typeof node.attrs?.src === 'string') {
    target.add(node.attrs.src)
  }
  for (const child of node.content ?? []) collectImageSrcs(child, target)
}

async function prepareImages(doc: JSONContent): Promise<Map<string, PreparedImage>> {
  const sources = new Set<string>()
  collectImageSrcs(doc, sources)
  const prepared = new Map<string, PreparedImage>()
  let webpIndex = 0
  for (const src of sources) {
    const decoded = decodeDataUrl(src)
    if (!decoded) continue
    if (decoded.type === 'webp' || decoded.type === 'avif') {
      const transcoded = await transcodeToPng(src)
      if (transcoded) {
        const size = fitTransformation({ width: transcoded.width, height: transcoded.height })
        prepared.set(src, { type: 'png', data: transcoded.data, ...size })
        continue
      }
      if (decoded.type === 'webp') {
        const size = fitTransformation(readImageDimensions('webp', decoded.data))
        const placeholderBytes = makeUniquePlaceholderPng(++webpIndex)
        prepared.set(src, {
          type: 'png',
          data: placeholderBytes,
          ...size,
          webpReplacement: { placeholderBytes, webpBytes: decoded.data },
        })
      }
      continue
    }
    const size = fitTransformation(readImageDimensions(decoded.type, decoded.data))
    prepared.set(src, { type: decoded.type, data: decoded.data, ...size })
  }
  return prepared
}

function bytesEqual(left: Uint8Array, right: Uint8Array): boolean {
  if (left.length !== right.length) return false
  for (let index = 0; index < left.length; index++) {
    if (left[index] !== right[index]) return false
  }
  return true
}

async function patchWebpEntries(docxBytes: Uint8Array, replacements: RawWebpReplacement[]): Promise<Uint8Array> {
  if (replacements.length === 0) return docxBytes
  const zip = await JSZip.loadAsync(docxBytes)
  const mediaEntries = Object.keys(zip.files).filter((path) => path.startsWith('word/media/'))
  const relsPath = 'word/_rels/document.xml.rels'
  let relsXml = (await zip.file(relsPath)?.async('string')) ?? ''
  let patched = false

  for (const entryPath of mediaEntries) {
    const file = zip.file(entryPath)
    if (!file) continue
    const content = await file.async('uint8array')
    const match = replacements.find((item) => bytesEqual(content, item.placeholderBytes))
    if (!match) continue
    const webpPath = entryPath.replace(/\.png$/i, '.webp')
    zip.remove(entryPath)
    zip.file(webpPath, match.webpBytes)
    const oldTarget = entryPath.slice('word/'.length)
    const newTarget = webpPath.slice('word/'.length)
    relsXml = relsXml.replaceAll(oldTarget, newTarget)
    patched = true
  }

  if (!patched) return docxBytes
  zip.file(relsPath, relsXml)
  const ctPath = '[Content_Types].xml'
  const ctXml = await zip.file(ctPath)?.async('string')
  if (ctXml && !/Extension="webp"/i.test(ctXml)) {
    zip.file(
      ctPath,
      ctXml.replace('</Types>', '<Default Extension="webp" ContentType="image/webp"/></Types>'),
    )
  }
  return zip.generateAsync({ type: 'uint8array' })
}

function textRunFromNode(node: JSONContent): TextRun {
  const marks = node.marks ?? []
  const has = (type: string) => marks.some((mark) => mark.type === type)
  const isCode = has('code')
  return new TextRun({
    text: node.text ?? '',
    bold: has('bold'),
    italics: has('italic'),
    strike: has('strike'),
    underline: has('underline') ? {} : undefined,
    font: isCode ? 'Consolas' : undefined,
    shading: isCode ? { type: ShadingType.CLEAR, fill: 'F4F4F5' } : undefined,
  })
}

function buildLink(href: string, run: TextRun): InlineChild {
  const trimmed = href.trim()
  if (!isSafeLinkHref(trimmed)) return run
  if (trimmed.startsWith('#')) {
    const anchor = trimmed.slice(1)
    return anchor ? new InternalHyperlink({ anchor, children: [run] }) : run
  }
  return new ExternalHyperlink({ link: trimmed, children: [run] })
}

function buildInline(nodes: JSONContent[] | undefined, ctx: BuildContext): InlineChild[] {
  const out: InlineChild[] = []
  for (const node of nodes ?? []) {
    if (node.type === 'text') {
      const linkMark = node.marks?.find((mark) => mark.type === 'link')
      const href = typeof linkMark?.attrs?.href === 'string' ? linkMark.attrs.href : ''
      const run = textRunFromNode(node)
      out.push(href ? buildLink(href, run) : run)
    } else if (node.type === 'hardBreak') {
      out.push(new TextRun({ break: 1 }))
    } else if (node.type === 'inlineMath') {
      const latex = String(node.attrs?.latex ?? '')
      if (latex) out.push(new DocxMath({ children: [new MathRun(latex)] }))
    } else if (node.type === 'image') {
      const image = typeof node.attrs?.src === 'string' ? ctx.images.get(node.attrs.src) : undefined
      if (image) {
        out.push(
          new ImageRun({
            type: image.type,
            data: image.data,
            transformation: { width: image.width, height: image.height },
          }),
        )
      }
    }
  }
  return out
}

function allocateOrderedReference(ctx: BuildContext): string {
  const reference = `fleet-ordered-${ctx.nextOrderedId.value++}`
  ctx.orderedConfigs.push({
    reference,
    levels: ORDERED_LEVELS.map((level) => ({
      level,
      format: 'decimal',
      text: `%${level + 1}.`,
      style: { paragraph: { indent: { left: 720 * (level + 1), hanging: 360 } } },
    })),
  })
  return reference
}

function quoteOptions(ctx: BuildContext) {
  if (ctx.quoteDepth <= 0) return {}
  return {
    indent: { left: 480 * ctx.quoteDepth },
    border: quoteBorder,
  }
}

function buildListParagraph(
  child: JSONContent,
  kind: 'bullet' | 'ordered',
  level: number,
  prefix: string,
  reference: string | undefined,
  ctx: BuildContext,
): Paragraph {
  const inline = buildInline(child.content, ctx)
  const indented = Boolean(prefix) || ctx.quoteDepth > 0
  return new Paragraph({
    bullet: kind === 'bullet' && !prefix ? { level } : undefined,
    numbering: reference && !prefix ? { reference, level } : undefined,
    indent: indented ? { left: 720 * (level + 1) + 480 * ctx.quoteDepth, hanging: 360 } : undefined,
    border: ctx.quoteDepth > 0 ? quoteBorder : undefined,
    children: prefix ? [new TextRun({ text: prefix }), ...inline] : inline,
  })
}

function buildList(node: JSONContent, kind: 'bullet' | 'ordered', level: number, ctx: BuildContext): DocxChild[] {
  const out: DocxChild[] = []
  const reference = kind === 'ordered' ? allocateOrderedReference(ctx) : undefined
  for (const item of node.content ?? []) {
    const prefix = item.type === 'taskItem' ? (item.attrs?.checked ? '[x] ' : '[ ] ') : ''
    for (const child of item.content ?? []) {
      if (child.type === 'paragraph') {
        out.push(buildListParagraph(child, kind, level, prefix, reference, ctx))
      } else if (child.type === 'bulletList' || child.type === 'taskList') {
        out.push(...buildList(child, 'bullet', level + 1, ctx))
      } else if (child.type === 'orderedList') {
        out.push(...buildList(child, 'ordered', level + 1, ctx))
      } else {
        out.push(...buildBlocks([child], ctx))
      }
    }
  }
  return out
}

function buildCodeBlock(node: JSONContent, ctx: BuildContext): Paragraph {
  const raw = (node.content ?? []).map((child) => child.text ?? '').join('')
  const lines = raw.split('\n')
  const children: TextRun[] = []
  for (let index = 0; index < lines.length; index++) {
    if (index > 0) children.push(new TextRun({ break: 1 }))
    children.push(new TextRun({ text: lines[index], font: 'Consolas', size: 20 }))
  }
  return new Paragraph({
    style: 'Code',
    shading: { type: ShadingType.CLEAR, fill: 'F4F4F5' },
    spacing: { before: 120, after: 120 },
    ...quoteOptions(ctx),
    children,
  })
}

function buildTable(node: JSONContent, ctx: BuildContext): Table {
  const rows = (node.content ?? []).map((rowNode) => {
    const cells = (rowNode.content ?? []).map((cellNode) => {
      const isHeader = cellNode.type === 'tableHeader'
      const cellChildren = buildBlocks(cellNode.content, { ...ctx, quoteDepth: 0 })
      return new TableCell({
        columnSpan: Number(cellNode.attrs?.colspan ?? 1),
        rowSpan: Number(cellNode.attrs?.rowspan ?? 1),
        shading: isHeader ? { type: ShadingType.CLEAR, fill: 'F4F4F5' } : undefined,
        children: cellChildren.length > 0 ? cellChildren : [new Paragraph('')],
      })
    })
    return new TableRow({
      tableHeader: rowNode.content?.some((cell) => cell.type === 'tableHeader') ?? false,
      children: cells,
    })
  })
  return new Table({
    width: { size: 100, type: WidthType.PERCENTAGE },
    borders: tableBorders,
    rows,
  })
}

function buildBlock(node: JSONContent, ctx: BuildContext): DocxChild[] {
  const quote = quoteOptions(ctx)
  if (node.type === 'heading') {
    const idx = Math.max(0, Math.min(headingLevels.length - 1, Number(node.attrs?.level ?? 1) - 1))
    return [new Paragraph({ heading: headingLevels[idx], ...quote, children: buildInline(node.content, ctx) })]
  }
  if (node.type === 'paragraph') {
    return [new Paragraph({ ...quote, children: buildInline(node.content, ctx) })]
  }
  if (node.type === 'blockquote') {
    return buildBlocks(node.content, { ...ctx, quoteDepth: ctx.quoteDepth + 1 })
  }
  if (node.type === 'codeBlock') return [buildCodeBlock(node, ctx)]
  if (node.type === 'bulletList' || node.type === 'taskList') return buildList(node, 'bullet', 0, ctx)
  if (node.type === 'orderedList') return buildList(node, 'ordered', 0, ctx)
  if (node.type === 'table') return [buildTable(node, ctx)]
  if (node.type === 'blockMath') {
    const latex = String(node.attrs?.latex ?? '')
    return latex ? [new Paragraph({ ...quote, children: [new DocxMath({ children: [new MathRun(latex)] })] })] : []
  }
  if (node.type === 'horizontalRule') {
    return [
      new Paragraph({
        ...quote,
        border: { ...quote.border, bottom: { style: BorderStyle.SINGLE, size: 6, color: 'D4D4D8', space: 4 } },
      }),
    ]
  }
  if (node.type === 'image') return [new Paragraph({ ...quote, children: buildInline([node], ctx) })]
  return []
}

function buildBlocks(nodes: JSONContent[] | undefined, ctx: BuildContext): DocxChild[] {
  return (nodes ?? []).flatMap((node) => buildBlock(node, ctx))
}

export async function tiptapToDocxBytes(doc: JSONContent): Promise<Uint8Array> {
  const images = await prepareImages(doc)
  const ctx: BuildContext = {
    orderedConfigs: [],
    nextOrderedId: { value: 1 },
    quoteDepth: 0,
    images,
  }
  const children = buildBlocks(doc.content, ctx)
  const document = new Document({
    styles: {
      paragraphStyles: [
        {
          id: 'Code',
          name: 'Code',
          basedOn: 'Normal',
          run: { font: 'Consolas', size: 20 },
          paragraph: {
            shading: { type: ShadingType.CLEAR, fill: 'F4F4F5' },
            spacing: { before: 120, after: 120 },
          },
        },
      ],
    },
    numbering: {
      config: ctx.orderedConfigs,
    },
    sections: [{ children: children.length > 0 ? children : [new Paragraph('')] }],
  })
  const blob = await Packer.toBlob(document)
  const rawBytes = new Uint8Array(await blob.arrayBuffer())
  const replacements = Array.from(images.values()).flatMap((image) =>
    image.webpReplacement ? [image.webpReplacement] : [],
  )
  return patchWebpEntries(rawBytes, replacements)
}
