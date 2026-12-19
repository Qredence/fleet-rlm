import { Alert, AlertDescription } from '@/components/ui/alert'
import { Skeleton } from '@/components/ui/skeleton'
import { typeClass } from '@/lib/type-scale'
import { cn } from '@/lib/utils'

export function PanelLoading({ label }: { label: string }) {
  return (
    <div role="status" aria-label={label} className="flex flex-col gap-2 px-2.5 py-3">
      {['w-full', 'w-full', 'w-3/4'].map((width, index) => <Skeleton key={index} className={cn('h-10 bg-hover motion-reduce:animate-none', width)} />)}
    </div>
  )
}

export function PanelError({ children }: { children: string }) {
  return <Alert variant="destructive"><AlertDescription>{children}</AlertDescription></Alert>
}

export function PanelHint({ children }: { children: string }) {
  return <p className={cn(typeClass('body'), 'px-2.5 py-3 text-muted-foreground')}>{children}</p>
}
