// @vitest-environment jsdom
import '@/test/dom'
import JSZip from 'jszip'
import { describe, expect, it } from 'vitest'
import { docxBytesToTiptap, tiptapToDocxBytes } from './docx-codec'

const samplePngDataUrl =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='

describe('docx-codec', () => {
  it('round-trips headings, marks, links, lists, tables, code, math, and embedded PNG images', async () => {
    const sourceDoc = {
      type: 'doc',
      content: [
        { type: 'heading', attrs: { level: 1 }, content: [{ type: 'text', text: 'Depot Summary' }] },
        {
          type: 'paragraph',
          content: [
            { type: 'text', text: 'Bold', marks: [{ type: 'bold' }] },
            { type: 'text', text: ' and ' },
            { type: 'text', text: 'link', marks: [{ type: 'link', attrs: { href: 'https://example.com' } }] },
            { type: 'text', text: ' and ' },
            { type: 'inlineMath', attrs: { latex: 'x^2 + 1' } },
          ],
        },
        {
          type: 'bulletList',
          content: [
            { type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Item A' }] }] },
            { type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Item B' }] }] },
          ],
        },
        {
          type: 'orderedList',
          content: [
            { type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'First' }] }] },
          ],
        },
        {
          type: 'codeBlock',
          content: [{ type: 'text', text: 'print("hello")' }],
        },
        {
          type: 'table',
          content: [
            {
              type: 'tableRow',
              content: [
                { type: 'tableHeader', attrs: { colspan: 1, rowspan: 1 }, content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Metric' }] }] },
                { type: 'tableHeader', attrs: { colspan: 1, rowspan: 1 }, content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Value' }] }] },
              ],
            },
            {
              type: 'tableRow',
              content: [
                { type: 'tableCell', attrs: { colspan: 1, rowspan: 1 }, content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Crates' }] }] },
                { type: 'tableCell', attrs: { colspan: 1, rowspan: 1 }, content: [{ type: 'paragraph', content: [{ type: 'text', text: '42' }] }] },
              ],
            },
          ],
        },
        { type: 'blockMath', attrs: { latex: 'a + b = c' } },
        { type: 'image', attrs: { src: samplePngDataUrl, alt: 'pixel' } },
      ],
    }

    const bytes = await tiptapToDocxBytes(sourceDoc)
    expect(bytes.byteLength).toBeGreaterThan(500)

    const parsed = await docxBytesToTiptap(bytes)
    const content = parsed.content ?? []
    const serialized = JSON.stringify(parsed)

    expect(content.some((node) => node.type === 'heading' && node.attrs?.level === 1)).toBe(true)
    expect(serialized).toContain('Depot Summary')
    expect(serialized).toContain('"type":"bold"')
    expect(serialized).toContain('https://example.com')
    expect(serialized).toContain('"type":"bulletList"')
    expect(serialized).toContain('"type":"orderedList"')
    expect(serialized).toContain('"type":"table"')
    expect(serialized).toContain('Crates')
    expect(serialized).toContain('print(\\"hello\\")')
    expect(serialized).toContain('x^2 + 1')
    expect(serialized).toContain('a + b = c')
    expect(serialized).toContain('data:image/png;base64,')
  })

  it('drops unsafe hyperlink schemes from Word relationships', async () => {
    const zip = new JSZip()
    zip.file(
      'word/document.xml',
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
      <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                  xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
        <w:body>
          <w:p><w:hyperlink r:id="rIdBad"><w:r><w:t>Click</w:t></w:r></w:hyperlink></w:p>
        </w:body>
      </w:document>`,
    )
    zip.file(
      'word/_rels/document.xml.rels',
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
      <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
        <Relationship Id="rIdBad" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="javascript:alert(1)" TargetMode="External"/>
      </Relationships>`,
    )
    const bytes = await zip.generateAsync({ type: 'uint8array' })
    const doc = await docxBytesToTiptap(bytes)
    const serialized = JSON.stringify(doc)
    expect(serialized).toContain('Click')
    expect(serialized).not.toContain('javascript:')
  })

  it('rejects archives exceeding the 500-entry safety limit', async () => {
    const zip = new JSZip()
    for (let i = 0; i < 501; i++) zip.file(`word/f${i}.xml`, '<x/>')
    const bytes = await zip.generateAsync({ type: 'uint8array' })
    await expect(docxBytesToTiptap(bytes)).rejects.toThrow(/500-entry/)
  })

  it('rejects compressed XML bombs exceeding the 20 MB budget while streaming', async () => {
    const zip = new JSZip()
    zip.file('word/document.xml', 'a'.repeat(21 * 1024 * 1024))
    const bytes = await zip.generateAsync({ type: 'uint8array', compression: 'DEFLATE' })
    expect(bytes.byteLength).toBeLessThan(200 * 1024)
    await expect(docxBytesToTiptap(bytes)).rejects.toThrow(/20 MB/)
  })

  it('converts OMML fractions, radicals, n-ary defaults, delimiters, functions, matrices, and scripts', async () => {
    const zip = new JSZip()
    zip.file(
      'word/document.xml',
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
      <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                  xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">
        <w:body>
          <w:p>
            <m:oMath>
              <m:f><m:num><m:r><m:t>a</m:t></m:r></m:num><m:den><m:r><m:t>b</m:t></m:r></m:den></m:f>
              <m:rad><m:deg><m:r><m:t>3</m:t></m:r></m:deg><m:e><m:r><m:t>x</m:t></m:r></m:e></m:rad>
              <m:nary><m:sub><m:r><m:t>0</m:t></m:r></m:sub><m:sup><m:r><m:t>1</m:t></m:r></m:sup><m:e><m:r><m:t>y</m:t></m:r></m:e></m:nary>
              <m:d><m:dPr><m:begChr m:val="{"/><m:sepChr m:val=";"/><m:endChr m:val="}"/></m:dPr><m:e><m:r><m:t>p</m:t></m:r></m:e><m:e><m:r><m:t>q</m:t></m:r></m:e></m:d>
              <m:func><m:fName><m:r><m:t>\\sin</m:t></m:r></m:fName><m:e><m:r><m:t>t</m:t></m:r></m:e></m:func>
              <m:m><m:mr><m:e><m:r><m:t>1</m:t></m:r></m:e><m:e><m:r><m:t>2</m:t></m:r></m:e></m:mr></m:m>
            </m:oMath>
          </w:p>
        </w:body>
      </w:document>`,
    )
    const bytes = await zip.generateAsync({ type: 'uint8array' })
    const parsed = await docxBytesToTiptap(bytes)
    const serialized = JSON.stringify(parsed)
    expect(serialized).toContain('\\\\frac{a}{b}')
    expect(serialized).toContain('\\\\sqrt[3]{x}')
    expect(serialized).toContain('\\\\int_{0}^{1} y')
    expect(serialized).toContain('\\\\{p; q\\\\}')
    expect(serialized).toContain('\\\\sin t')
    expect(serialized).toContain('\\\\begin{matrix}1 & 2\\\\end{matrix}')
  })

  it('preserves webp images, image aspect ratio, multi-list numbering, internal anchors, nested blockquotes, and empty code blocks', async () => {
    const webpDataUrl =
      'data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA='
    // Minimal PNG header declaring 800x400 (2:1 aspect ratio).
    const pngHeader = new Uint8Array([
      0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
      0x00, 0x00, 0x00, 0x0d, 0x49, 0x48, 0x44, 0x52,
      0x00, 0x00, 0x03, 0x20, // 800
      0x00, 0x00, 0x01, 0x90, // 400
      0x08, 0x06, 0x00, 0x00, 0x00,
    ])
    const widePngUrl = `data:image/png;base64,${btoa(String.fromCharCode(...pngHeader))}`

    const doc = {
      type: 'doc',
      content: [
        {
          type: 'paragraph',
          content: [
            { type: 'text', text: 'Jump', marks: [{ type: 'link', attrs: { href: '#section-1' } }] },
          ],
        },
        {
          type: 'orderedList',
          content: [{ type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'One' }] }] }],
        },
        {
          type: 'orderedList',
          content: [{ type: 'listItem', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Restarted' }] }] }],
        },
        {
          type: 'blockquote',
          content: [
            { type: 'paragraph', content: [{ type: 'text', text: 'Outer quote' }] },
            {
              type: 'blockquote',
              content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Inner quote' }] }],
            },
            { type: 'codeBlock', content: [{ type: 'text', text: 'const x = 1' }] },
          ],
        },
        { type: 'codeBlock' },
        { type: 'image', attrs: { src: widePngUrl, alt: 'wide' } },
        { type: 'image', attrs: { src: webpDataUrl, alt: 'webp' } },
      ],
    }

    const bytes = await tiptapToDocxBytes(doc)
    const zip = await JSZip.loadAsync(bytes)
    const documentXml = (await zip.file('word/document.xml')?.async('string')) ?? ''
    const contentTypesXml = (await zip.file('[Content_Types].xml')?.async('string')) ?? ''

    expect(documentXml).toContain('w:anchor="section-1"')
    expect(documentXml).toContain('Outer quote')
    expect(documentXml).toContain('Inner quote')
    expect(documentXml).toContain('const x = 1')
    expect(contentTypesXml).toContain('Extension="webp"')

    const numIds = Array.from(documentXml.matchAll(/<w:numId w:val="(\d+)"\/>/g), (match) => match[1])
    expect(new Set(numIds).size).toBeGreaterThanOrEqual(2)

    const extentMatch = /cx="(\d+)" cy="(\d+)"/.exec(documentXml)
    expect(extentMatch).toBeTruthy()
    const ratio = Number(extentMatch![1]) / Number(extentMatch![2])
    expect(ratio).toBeCloseTo(2, 1)

    const reparsed = await docxBytesToTiptap(bytes)
    const serialized = JSON.stringify(reparsed)
    expect(serialized).toContain('data:image/webp;base64,')
    expect(serialized).toContain('"type":"codeBlock"')
    expect(serialized).toContain('#section-1')
  })

  it('normalizes ../ media paths, rejects root escapes, unwraps sdt/ins/fldSimple, reconciles code marks, and splits mixed lists', async () => {
    const zip = new JSZip()
    zip.file(
      'word/document.xml',
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
      <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                  xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
                  xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
        <w:body>
          <w:sdt><w:sdtContent>
            <w:p><w:ins><w:r><w:t>Inserted</w:t></w:r></w:ins><w:fldSimple w:instr="PAGE"><w:r><w:t>3</w:t></w:r></w:fldSimple></w:p>
          </w:sdtContent></w:sdt>
          <w:p><w:r><w:rPr><w:b/><w:rFonts w:ascii="Consolas"/></w:rPr><w:t>codeOnly</w:t></w:r></w:p>
          <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Bullet</w:t></w:r></w:p>
          <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr></w:pPr><w:r><w:t>Ordered</w:t></w:r></w:p>
          <w:p>
            <w:r><w:drawing><a:blip r:embed="rImgOk"/></w:drawing></w:r>
            <w:r><w:drawing><a:blip r:embed="rImgEscape"/></w:drawing></w:r>
          </w:p>
        </w:body>
      </w:document>`,
    )
    zip.file(
      'word/_rels/document.xml.rels',
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
      <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
        <Relationship Id="rImgOk" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../word/media/ok.png"/>
        <Relationship Id="rImgEscape" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../../secret.png"/>
      </Relationships>`,
    )
    zip.file(
      'word/numbering.xml',
      `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
      <w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
        <w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/></w:lvl></w:abstractNum>
        <w:abstractNum w:abstractNumId="2"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/></w:lvl></w:abstractNum>
        <w:num w:numId="1"><w:abstractNumId w:val="1"/></w:num>
        <w:num w:numId="2"><w:abstractNumId w:val="2"/></w:num>
      </w:numbering>`,
    )
    zip.file('word/media/ok.png', new Uint8Array([137, 80, 78, 71]))
    zip.file('secret.png', new Uint8Array([1, 2, 3]))

    const bytes = await zip.generateAsync({ type: 'uint8array' })
    const parsed = await docxBytesToTiptap(bytes)
    const content = parsed.content ?? []
    const serialized = JSON.stringify(parsed)

    expect(serialized).toContain('Inserted')
    expect(serialized).toContain('"text":"3"')
    expect(serialized).toContain('data:image/png;base64,iVBORw==')
    expect(serialized).not.toContain('AQID')

    const codePara = content.find((node) => JSON.stringify(node).includes('codeOnly'))
    expect(codePara?.content?.[0].marks).toEqual([{ type: 'code' }])

    const listTypes = content.filter((node) => node.type === 'bulletList' || node.type === 'orderedList').map((n) => n.type)
    expect(listTypes).toEqual(['bulletList', 'orderedList'])
  })
})
