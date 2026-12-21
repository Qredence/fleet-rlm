import { useEffect, useRef, useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { errorMessage } from '@/lib/api'

const blockedTags = 'script, iframe, object, embed'
const allowedHref = /^(?:https?:|mailto:|#)/i
const externalHref = /^https?:/i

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

function sanitizeElement(element: Element) {
  for (const attr of Array.from(element.attributes)) {
    const name = attr.name.toLowerCase()
    if (name.startsWith('on')) {
      element.removeAttribute(attr.name)
      continue
    }
    if (name !== 'href') continue
    const value = attr.value.trim()
    if (!allowedHref.test(value)) {
      element.removeAttribute(attr.name)
    } else if (externalHref.test(value)) {
      element.setAttribute('target', '_blank')
      element.setAttribute('rel', 'noopener noreferrer')
    }
  }
}

function sanitizeRenderedDocument(root: HTMLElement) {
  for (const node of root.querySelectorAll(blockedTags)) node.remove()
  for (const element of root.querySelectorAll('*')) sanitizeElement(element)
}

export function DocxPreview({ bytes }: { bytes: Uint8Array }) {
  const hostRef = useRef<HTMLDivElement>(null)
  const [ready, setReady] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const host = hostRef.current
    if (!host) return
    const shadow = host.shadowRoot ?? host.attachShadow({ mode: 'open' })
    let closed = false

    async function render() {
      setReady(false)
      setError('')
      const style = document.createElement('style')
      style.textContent = shadowStyles
      const styleContainer = document.createElement('div')
      styleContainer.className = 'docx-preview-styles'
      const bodyContainer = document.createElement('div')
      bodyContainer.className = 'docx-preview-body'
      shadow.replaceChildren(style, styleContainer, bodyContainer)

      const { renderAsync } = await import('docx-preview')
      if (closed) return
      await renderAsync(bytes.slice(), bodyContainer, styleContainer, {
        inWrapper: true,
        ignoreWidth: false,
        ignoreHeight: false,
        breakPages: true,
        useBase64URL: false,
      })
      if (closed) return
      sanitizeRenderedDocument(bodyContainer)
      setReady(true)
    }

    void render().catch((failure) => {
      if (!closed) {
        shadow.replaceChildren()
        setError(errorMessage(failure))
      }
    })
    return () => {
      closed = true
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
