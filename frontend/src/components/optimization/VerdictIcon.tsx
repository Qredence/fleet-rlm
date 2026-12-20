import { AlertTriangle, CheckCircle2, Clock, XCircle } from 'lucide-react'
import type { VerdictKind } from './optimization-report'

const ICONS = {
  pass: [CheckCircle2, 'text-success'],
  fail: [XCircle, 'text-destructive'],
  warn: [AlertTriangle, 'text-warning'],
  pending: [Clock, 'text-muted-foreground'],
} as const

/** `className` sets the size and offset. The text next to the icon carries its meaning. */
export function VerdictIcon({ kind, className }: { kind: VerdictKind; className: string }) {
  const [Icon, color] = ICONS[kind]
  return <Icon className={`${className} shrink-0 ${color}`} aria-hidden="true" />
}
