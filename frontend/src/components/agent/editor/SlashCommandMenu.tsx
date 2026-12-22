import { forwardRef, useId, useImperativeHandle, useState } from 'react'
import { cn } from '@/lib/utils'
import type { SlashCommandItem } from './types'

export interface SlashCommandMenuHandle {
  onKeyDown: (event: KeyboardEvent) => boolean
}

interface SlashCommandMenuProps {
  items: SlashCommandItem[]
  command: (item: SlashCommandItem) => void
}

export const SlashCommandMenu = forwardRef<SlashCommandMenuHandle, SlashCommandMenuProps>(
  function SlashCommandMenu({ items, command }, ref) {
    const listId = useId()
    const [selectedIndex, setSelectedIndex] = useState(0)
    const activeIndex = items.length > 0 ? Math.min(selectedIndex, items.length - 1) : 0
    const optionId = (index: number) => `${listId}-option-${index}`

    useImperativeHandle(ref, () => ({
      onKeyDown(event: KeyboardEvent) {
        if (items.length === 0) return false
        if (event.key === 'ArrowUp') {
          setSelectedIndex((prev) => (prev + items.length - 1) % items.length)
          return true
        }
        if (event.key === 'ArrowDown') {
          setSelectedIndex((prev) => (prev + 1) % items.length)
          return true
        }
        if (event.key === 'Enter') {
          command(items[activeIndex])
          return true
        }
        return false
      },
    }))

    if (items.length === 0) {
      return (
        <div
          role="listbox"
          aria-label="Insert block"
          className="w-60 rounded-lg border bg-popover p-2 text-xs text-muted-foreground shadow-md"
        >
          No matching commands
        </div>
      )
    }

    return (
      <div
        role="listbox"
        aria-label="Insert block"
        aria-activedescendant={optionId(activeIndex)}
        className="max-h-64 w-64 overflow-y-auto rounded-lg border bg-popover p-1 text-popover-foreground shadow-md"
      >
        {items.map((item, index) => {
          const active = index === activeIndex
          return (
            <button
              key={item.id}
              id={optionId(index)}
              type="button"
              role="option"
              aria-selected={active}
              className={cn(
                'flex w-full flex-col items-start rounded-md px-2.5 py-1.5 text-left outline-none',
                active ? 'bg-accent text-accent-foreground' : 'hover:bg-accent/60',
              )}
              onMouseEnter={() => setSelectedIndex(index)}
              onClick={() => command(item)}
            >
              <span className="text-sm font-medium">{item.title}</span>
              <span className="text-xs text-muted-foreground">{item.description}</span>
            </button>
          )
        })}
      </div>
    )
  },
)
