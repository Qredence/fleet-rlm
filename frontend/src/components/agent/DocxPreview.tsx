import { useEffect, useRef, useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { errorMessage } from '@/lib/api'

const blockedTagNames = new Set([
  'script',
  'iframe',
  'object',
  'embed',
  'foreignobject',
  'animate',
  'animatemotion',
  'animatetransform',
  'set',
  'mpath',
  'discard',
  'link',
  'meta',
  'base',
  'portal',
])
const strippedAttrs = new Set(['formaction', 'action', 'srcdoc', 'ping', 'background', 'poster'])
const allowedHref = /^(?:https?:|mailto:|#)/i
const externalHref = /^https?:/i
const allowedMediaSrc = /^(?:blob:|data:image\/(?:png|jpe?g|gif|webp|avif|bmp);base64,|\/(?!\/))/i
const allowedStyleDataUrl = /^data:(?:font\/|application\/(?:font|x-font|vnd\.ms-fontobject|octet-stream)|image\/(?:png|jpe?g|gif|webp|avif|bmp);base64,)/i
const svgNs = 'http://www.w3.org/2000/svg'

const shadowStyles = `
:host {
  display: block;
  max-width: 100%;
}
.docx-preview-styles {
  display: contents;
}
.docx-preview-body {
  max-width: 100%;
  overflow-x: auto;
}
.docx-preview-body .docx-wrapper {
  background: transparent;
  padding: 0.5rem;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 1rem;
}
.docx-preview-body .docx-wrapper > section.docx {
  background: #fff;
  color: #111;
  box-shadow: 0 1px 4px rgb(0 0 0 / 0.18);
  max-width: 100%;
  box-sizing: border-box;
  overflow-wrap: anywhere;
}
`

function sanitizeStyleText(cssText: string): string {
  return cssText
    .replace(/@import\b[^;]*(?:;|$)/gi, '')
    .replace(/expression\s*\([^)]*\)/gi, '')
    .replace(/(?:java|vb)script\s*:/gi, '')
    .replace(/behavior\s*:[^;]*(?:;|$)/gi, '')
    .replace(/url\(\s*(['"]?)([^'")]+)\1\s*\)/gi, (_match, _quote: string, rawUrl: string) => {
      const value = rawUrl.trim()
      if (value.startsWith('#') || value.startsWith('blob:') || allowedStyleDataUrl.test(value)) {
        return `url("${value}")`
      }
      return 'none'
    })
}

function sanitizeHrefAttr(element: Element, attrName: string, rawValue: string) {
  const value = rawValue.trim()
  const isSvg = element.namespaceURI === svgNs
  const isImageLike = element.localName.toLowerCase() === 'image'
  if (isSvg && isImageLike) {
    if (!allowedMediaSrc.test(value) && !value.startsWith('#')) element.removeAttribute(attrName)
    return
  }
  if (isSvg) {
    if (!value.startsWith('#')) element.removeAttribute(attrName)
    return
  }
  if (!allowedHref.test(value)) {
    element.removeAttribute(attrName)
  } else if (externalHref.test(value)) {
    element.setAttribute('target', '_blank')
    element.setAttribute('rel', 'noopener noreferrer')
  }
}

function sanitizeAttribute(element: Element, attr: Attr) {
  const name = attr.name.toLowerCase()
  const local = attr.localName.toLowerCase()
  if (name.startsWith('on') || strippedAttrs.has(name)) {
    element.removeAttribute(attr.name)
    return
  }
  if (name === 'href' || name === 'xlink:href' || local === 'href') {
    sanitizeHrefAttr(element, attr.name, attr.value)
    return
  }
  if (name === 'src' && !allowedMediaSrc.test(attr.value.trim())) {
    element.removeAttribute(attr.name)
  }
}

function sanitizeRenderedDocument(root: HTMLElement) {
  for (const element of Array.from(root.querySelectorAll('*'))) {
    if (blockedTagNames.has(element.localName.toLowerCase())) {
      element.remove()
    }
  }
  for (const element of Array.from(root.querySelectorAll('*'))) {
    if (element.localName.toLowerCase() === 'style') {
      element.textContent = sanitizeStyleText(element.textContent ?? '')
    }
    for (const attr of Array.from(element.attributes)) {
      sanitizeAttribute(element, attr)
    }
  }
}

function collectBlobUrls(root: ParentNode, target: Set<string>) {
  for (const element of root.querySelectorAll('[src], [href], [xlink\\:href]')) {
    for (const name of ['src', 'href', 'xlink:href']) {
      const value = element.getAttribute(name)?.trim()
      if (value?.startsWith('blob:')) target.add(value)
    }
  }
}

function revokeBlobUrls(urls: Set<string>, root?: ParentNode) {
  if (root) collectBlobUrls(root, urls)
  for (const url of urls) {
    URL.revokeObjectURL(url)
  }
  urls.clear()
}

export function DocxPreview({ bytes }: { bytes: Uint8Array }) {
  const hostRef = useRef<HTMLDivElement>(null)
  const [ready, setReady] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const host = hostRef.current
    if (!host) return
    const shadow = host.shadowRoot ?? host.attachShadow({ mode: 'open' })
    const blobUrls = new Set<string>()
    let closed = false

    async function render() {
      setReady(false)
      setError('')
      revokeBlobUrls(blobUrls, shadow)
      shadow.replaceChildren()
      const style = document.createElement('style')
      style.textContent = shadowStyles
      const styleContainer = document.createElement('div')
      styleContainer.className = 'docx-preview-styles'
      const bodyContainer = document.createElement('div')
      bodyContainer.className = 'docx-preview-body'

      const { renderAsync } = await import('docx-preview')
      if (closed) return
      await renderAsync(bytes.slice(), bodyContainer, styleContainer, {
        inWrapper: true,
        ignoreWidth: false,
        ignoreHeight: false,
        breakPages: true,
        useBase64URL: true,
        renderAltChunks: false,
      })
      collectBlobUrls(styleContainer, blobUrls)
      collectBlobUrls(bodyContainer, blobUrls)
      if (closed) {
        revokeBlobUrls(blobUrls)
        return
      }
      sanitizeRenderedDocument(styleContainer)
      sanitizeRenderedDocument(bodyContainer)
      shadow.replaceChildren(style, styleContainer, bodyContainer)
      setReady(true)
    }

    void render().catch((failure) => {
      revokeBlobUrls(blobUrls, shadow)
      if (!closed) {
        shadow.replaceChildren()
        setError(errorMessage(failure))
      }
    })
    return () => {
      closed = true
      revokeBlobUrls(blobUrls, shadow)
      shadow.replaceChildren()
    }
  }, [bytes])

  return (
    <div className="max-h-[62dvh] overflow-auto bg-muted p-2 sm:p-4">
      {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
      {!ready && !error && <p role="status" className="p-4 text-muted-foreground">Loading document…</p>}
      <div
        ref={hostRef}
        hidden={!ready || Boolean(error)}
        role="document"
        aria-label="Word document preview"
      />
    </div>
  )
}
