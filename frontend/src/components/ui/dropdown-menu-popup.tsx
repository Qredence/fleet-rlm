import { Fragment, useEffect, useRef, type ComponentProps, type ReactNode, type RefObject } from 'react'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuRadioGroup, DropdownMenuRadioItem,
  DropdownMenuSeparator, DropdownMenuSub, DropdownMenuSubContent, DropdownMenuSubTrigger,
} from './dropdown-menu'

interface MenuActionItem {
  kind?: 'item'
  label: string
  icon: ReactNode
  disabled?: boolean
  variant?: 'default' | 'destructive'
  className?: string
  separatorBefore?: boolean
  /** The item sends focus somewhere else, so it runs once the menu has closed and let go of focus. */
  movesFocus?: boolean
  onSelect: () => void
}

interface MenuChoiceOption {
  value: string
  label: string
  icon: ReactNode
  disabled?: boolean
  className?: string
  onSelect: () => void
}

interface MenuSubmenuItem {
  kind: 'submenu'
  label: string
  icon: ReactNode
  detail?: string
  disabled?: boolean
  separatorBefore?: boolean
  choices: {
    value: string
    options: MenuChoiceOption[]
  }
}

export type MenuItem = MenuActionItem | MenuSubmenuItem

export type DropdownMenuOptions = Pick<ComponentProps<typeof DropdownMenuContent>, 'align' | 'side' | 'sideOffset' | 'className'> & {
  modal?: boolean
} & (
  | { items: MenuItem[]; choices?: never }
  | { items?: never; choices: { value: string; options: MenuChoiceOption[] } }
)

type DropdownMenuPopupProps = DropdownMenuOptions & {
  anchor: RefObject<HTMLButtonElement | null>
  triggerId: string
  keyboardStart: 'first' | 'last' | null
  open: boolean
  onOpenChange: (open: boolean) => void
}

function renderChoices(choices: { value: string; options: MenuChoiceOption[] }) {
  return (
    <DropdownMenuRadioGroup value={choices.value}>
      {choices.options.map(({ label, value, icon, disabled, className, onSelect }) => (
        <DropdownMenuRadioItem
          key={value}
          value={value}
          disabled={disabled}
          className={className}
          onClick={onSelect}
        >
          {icon}{label}
        </DropdownMenuRadioItem>
      ))}
    </DropdownMenuRadioGroup>
  )
}

function MenuItemNode({ entry, onSchedule }: { entry: MenuItem; onSchedule: (fn: () => void) => void }) {
  if (entry.kind === 'submenu') {
    return (
      <Fragment>
        {entry.separatorBefore && <DropdownMenuSeparator />}
        <DropdownMenuSub>
          <DropdownMenuSubTrigger disabled={entry.disabled}>
            {entry.icon}
            <span className="flex-1">{entry.label}</span>
            {entry.detail && <span className="text-xs text-muted-foreground">{entry.detail}</span>}
          </DropdownMenuSubTrigger>
          <DropdownMenuSubContent>
            {renderChoices(entry.choices)}
          </DropdownMenuSubContent>
        </DropdownMenuSub>
      </Fragment>
    )
  }
  const { kind: _kind, label, icon, movesFocus = false, separatorBefore, onSelect, ...props } = entry
  return (
    <Fragment>
      {separatorBefore && <DropdownMenuSeparator />}
      <DropdownMenuItem {...props} onClick={movesFocus ? () => onSchedule(onSelect) : onSelect}>
        {icon}{label}
      </DropdownMenuItem>
    </Fragment>
  )
}

export function DropdownMenuPopup({
  anchor, triggerId, keyboardStart, open, onOpenChange, modal, items, choices, ...content
}: DropdownMenuPopupProps) {
  const popup = useRef<HTMLDivElement>(null)
  const afterClose = useRef<(() => void) | null>(null)
  useEffect(() => {
    if (!open || !keyboardStart) return
    // The trigger lives outside the lazy root, so forward its keyboard opening intent once the popup mounts.
    const frame = window.requestAnimationFrame(() => {
      const menu = popup.current
      if (!menu || (document.activeElement !== menu && document.activeElement !== anchor.current)) return
      const options = menu.querySelectorAll<HTMLElement>('[role^="menuitem"]:not([aria-disabled="true"], [data-disabled])')
      const item = keyboardStart === 'first' ? options[0] : options[options.length - 1]
      item?.focus()
    })
    return () => window.cancelAnimationFrame(frame)
  }, [anchor, keyboardStart, open])

  return (
    <DropdownMenu
      open={open}
      modal={modal}
      onOpenChange={(next, { event }) => {
        // The external trigger toggles on click after the primitive handles pointer dismissal.
        if (!next && event.target instanceof Node && anchor.current?.contains(event.target)) return
        onOpenChange(next)
      }}
      onOpenChangeComplete={(nextOpen) => {
        if (nextOpen) return
        const select = afterClose.current
        afterClose.current = null
        select?.()
      }}
    >
      <DropdownMenuContent {...content} anchor={anchor} aria-labelledby={triggerId} finalFocus={() => afterClose.current ? false : anchor.current} render={<div ref={popup} />}>
        {choices ? renderChoices(choices) : items.map((entry) => (
          <MenuItemNode key={entry.label} entry={entry} onSchedule={(fn) => { afterClose.current = fn }} />
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
