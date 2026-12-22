/** Lightweight, strictly MIT OMML (`<m:oMath>`) <-> LaTeX helpers for client-side `.docx` round-trips. */

const mathNs = 'http://schemas.openxmlformats.org/officeDocument/2006/math'

function localName(node: Element): string {
  return node.localName || node.nodeName.split(':').at(-1) || ''
}

function childElements(parent: Element): Element[] {
  return Array.from(parent.children)
}

function findChild(parent: Element, name: string): Element | undefined {
  return childElements(parent).find((child) => localName(child) === name)
}

function readText(node: Element | undefined): string {
  if (!node) return ''
  return childElements(node).map(ommlNodeToLatex).join('')
}

function readRunText(element: Element): string {
  let out = ''
  for (const child of childElements(element)) {
    if (localName(child) === 't') out += child.textContent ?? ''
  }
  return out
}

function convertFraction(element: Element): string {
  const num = readText(findChild(element, 'num'))
  const den = readText(findChild(element, 'den'))
  return `\\frac{${num}}{${den}}`
}

function convertRadical(element: Element): string {
  const deg = readText(findChild(element, 'deg')).trim()
  const base = readText(findChild(element, 'e'))
  return deg ? `\\sqrt[${deg}]{${base}}` : `\\sqrt{${base}}`
}

const naryOperators: ReadonlyMap<string, string> = new Map([
  ['∫', '\\int'],
  ['∬', '\\iint'],
  ['∭', '\\iiint'],
  ['∮', '\\oint'],
  ['∏', '\\prod'],
  ['∐', '\\coprod'],
  ['∑', '\\sum'],
  ['⋃', '\\bigcup'],
  ['⋂', '\\bigcap'],
])

function mathAttr(element: Element | undefined, name: string): string | null {
  if (!element) return null
  return element.getAttribute(`m:${name}`) ?? element.getAttributeNS(mathNs, name) ?? element.getAttribute(name)
}

function escapeLatexDelimiter(delimiter: string): string {
  if (delimiter === '{') return '\\{'
  if (delimiter === '}') return '\\}'
  return delimiter
}

function convertNary(element: Element): string {
  const props = findChild(element, 'naryPr')
  const chrEl = props && findChild(props, 'chr')
  const symbol = mathAttr(chrEl, 'val') ?? '∫'
  const op = naryOperators.get(symbol) ?? symbol
  const sub = readText(findChild(element, 'sub')).trim()
  const sup = readText(findChild(element, 'sup')).trim()
  const body = readText(findChild(element, 'e'))
  const limits = `${sub ? `_{${sub}}` : ''}${sup ? `^{${sup}}` : ''}`
  return `${op}${limits} ${body}`.trim()
}

function convertDelimiter(element: Element): string {
  const props = findChild(element, 'dPr')
  const open = escapeLatexDelimiter(mathAttr(props && findChild(props, 'begChr'), 'val') ?? '(')
  const close = escapeLatexDelimiter(mathAttr(props && findChild(props, 'endChr'), 'val') ?? ')')
  const sepEl = props && findChild(props, 'sepChr')
  const rawSep = sepEl ? (mathAttr(sepEl, 'val') ?? '') : ','
  const sep = rawSep ? `${escapeLatexDelimiter(rawSep)} ` : ' '
  const body = childElements(element)
    .filter((child) => localName(child) === 'e')
    .map(readText)
    .join(sep)
  return `${open}${body}${close}`
}

function convertMatrix(element: Element): string {
  const rows = childElements(element)
    .filter((child) => localName(child) === 'mr')
    .map((row) =>
      childElements(row)
        .filter((cell) => localName(cell) === 'e')
        .map(readText)
        .join(' & '),
    )
    .join(' \\\\ ')
  return `\\begin{matrix}${rows}\\end{matrix}`
}

function convertPreScript(element: Element): string {
  const sub = readText(findChild(element, 'sub')).trim()
  const sup = readText(findChild(element, 'sup')).trim()
  const base = readText(findChild(element, 'e'))
  return `{}${sub ? `_{${sub}}` : ''}${sup ? `^{${sup}}` : ''}${base}`
}

function convertAccent(element: Element): string {
  const chr = mathAttr(findChild(findChild(element, 'accPr') ?? element, 'chr'), 'val')
  const base = readText(findChild(element, 'e'))
  if (chr === '\u0303' || chr === '~') return `\\tilde{${base}}`
  if (chr === '\u0304' || chr === '\u00AF') return `\\bar{${base}}`
  if (chr === '\u20D7' || chr === '\u2192') return `\\vec{${base}}`
  return `\\hat{${base}}`
}

function convertCompositeOmml(name: string, element: Element): string | null {
  switch (name) {
    case 'f':
      return convertFraction(element)
    case 'sSup':
      return `${readText(findChild(element, 'e'))}^{${readText(findChild(element, 'sup'))}}`
    case 'sSub':
      return `${readText(findChild(element, 'e'))}_{${readText(findChild(element, 'sub'))}}`
    case 'sSubSup':
      return `${readText(findChild(element, 'e'))}_{${readText(findChild(element, 'sub'))}}^{${readText(findChild(element, 'sup'))}}`
    case 'sPre':
      return convertPreScript(element)
    case 'rad':
      return convertRadical(element)
    case 'nary':
      return convertNary(element)
    case 'd':
      return convertDelimiter(element)
    case 'func':
      return `${readText(findChild(element, 'fName'))} ${readText(findChild(element, 'e'))}`.trim()
    case 'm':
      return convertMatrix(element)
    case 'eqArr':
      return childElements(element).filter((child) => localName(child) === 'e').map(readText).join(' \\\\ ')
    case 'limLow':
      return `${readText(findChild(element, 'e'))}_{${readText(findChild(element, 'lim'))}}`
    case 'limUpp':
      return `${readText(findChild(element, 'e'))}^{${readText(findChild(element, 'lim'))}}`
    case 'bar':
      return `\\bar{${readText(findChild(element, 'e'))}}`
    case 'acc':
      return convertAccent(element)
    default:
      return null
  }
}

export function ommlNodeToLatex(element: Element): string {
  const name = localName(element)
  if (name === 'r') return readRunText(element)
  if (name === 't') return element.textContent ?? ''
  if (name.endsWith('Pr')) return ''
  const composite = convertCompositeOmml(name, element)
  if (composite !== null) return composite
  return readText(element)
}

export function isMathElement(element: Element): boolean {
  const name = localName(element)
  return name === 'oMath' || name === 'oMathPara'
}
