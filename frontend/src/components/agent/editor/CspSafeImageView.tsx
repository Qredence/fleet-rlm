import { NodeViewWrapper, type NodeViewProps } from '@tiptap/react'
import { ImageOff } from 'lucide-react'
import { isCspSafeImageSrc } from '@/lib/markdown-document'

export function CspSafeImageView({ node }: NodeViewProps) {
  const src = typeof node.attrs.src === 'string' ? node.attrs.src : ''
  const alt = typeof node.attrs.alt === 'string' ? node.attrs.alt : ''
  if (isCspSafeImageSrc(src)) {
    return (
      <NodeViewWrapper as="span" className="inline-block max-w-full">
        <img src={src} alt={alt} className="max-w-full rounded-md" />
      </NodeViewWrapper>
    )
  }
  return (
    <NodeViewWrapper
      as="span"
      contentEditable={false}
      className="inline-flex max-w-full items-center gap-1.5 rounded-md border bg-muted px-2 py-1 text-xs text-muted-foreground"
    >
      <ImageOff className="size-3.5 shrink-0" aria-hidden="true" />
      <span className="truncate">{alt || src || 'External image'}</span>
    </NodeViewWrapper>
  )
}
