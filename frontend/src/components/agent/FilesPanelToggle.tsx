import { PanelRight } from 'lucide-react'
import { IconButton } from '@/components/IconButton'
import type { FilesPanel } from '@/hooks/use-files-panel'

export function FilesPanelToggle({ panel }: { panel: FilesPanel }) {
  const { canDock, docked, drawerOpen, toggleButton, toggle } = panel
  const open = docked || drawerOpen
  return (
    <IconButton
      ref={toggleButton} label="Toggle Files panel" variant={open ? 'secondary' : 'ghost'}
      aria-expanded={open} aria-haspopup={canDock && !drawerOpen ? undefined : 'dialog'}
      onClick={toggle}
    >
      <PanelRight aria-hidden="true" />
    </IconButton>
  )
}
