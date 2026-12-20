import type { ComponentProps } from 'react'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'

/** An icon-only button that shows its name on hover and focus. `tooltip` shortens a label that names a file. */
export function IconButton({ label, tooltip = label, variant = 'ghost', size = 'icon-sm', ...props }: ComponentProps<typeof Button> & {
  label: string
  tooltip?: string
}) {
  return (
    <Tooltip>
      <TooltipTrigger render={<Button variant={variant} size={size} aria-label={label} {...props} />} />
      <TooltipContent>{tooltip}</TooltipContent>
    </Tooltip>
  )
}
