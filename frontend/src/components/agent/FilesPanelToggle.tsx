import { PanelRight } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { FilesPanel } from '@/hooks/use-files-panel'

export function FilesPanelToggle({ panel }: { panel: FilesPanel }) {
  const { canDock, docked, drawerOpen, toggleButton, toggle } = panel
  const open = docked || drawerOpen
  return (
    <Tooltip>
      <TooltipTrigger render={<Button
        ref={toggleButton} variant={open ? 'secondary' : 'ghost'} size="icon-sm"
        aria-label="Toggle Files panel" aria-expanded={open} aria-haspopup={canDock && !drawerOpen ? undefined : 'dialog'}
        onClick={toggle}
      />}>
        <PanelRight aria-hidden="true" />
      </TooltipTrigger>
      <TooltipContent>Toggle Files panel</TooltipContent>
    </Tooltip>
  )
}
