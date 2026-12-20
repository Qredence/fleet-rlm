import { AlertTriangle, CheckCircle2, Clock, XCircle } from 'lucide-react'
import { AnimatePresence, motion } from 'motion/react'
import { spring } from '@/lib/springs'
import { cn } from '@/lib/utils'
import type { VerdictKind } from './optimization-report'

const ICONS = {
  pass: [CheckCircle2, 'text-success'],
  fail: [XCircle, 'text-destructive'],
  warn: [AlertTriangle, 'text-warning'],
  pending: [Clock, 'text-muted-foreground'],
} as const

// The shared icon swap: both glyphs sit in one grid cell, and the arriving one outlasts the leaving one.
const SHOWN = {
  opacity: 1,
  scale: 1,
  filter: 'blur(0px)',
  transition: { type: 'tween', duration: spring.fast.duration, ease: 'easeOut' },
} as const
const HIDDEN = { opacity: 0, scale: 0.6, filter: 'blur(4px)' }
const LEAVING = { ...HIDDEN, transition: { type: 'tween', ...spring.fast.exit, ease: 'easeIn' } } as const

/** Crossfades when the verdict changes. `className` sets the size and offset, and the text next to
 *  the icon carries its meaning. */
export function VerdictIcon({ kind, className }: { kind: VerdictKind; className: string }) {
  const [Icon, color] = ICONS[kind]
  return (
    <span className={cn('grid shrink-0', className)} aria-hidden="true">
      <AnimatePresence initial={false}>
        <motion.span
          key={kind}
          className={cn('col-start-1 row-start-1 flex', color)}
          data-verdict={kind}
          initial={HIDDEN}
          animate={SHOWN}
          exit={LEAVING}
        >
          <Icon className="size-full" />
        </motion.span>
      </AnimatePresence>
    </span>
  )
}
