import { ChevronDown } from 'lucide-react'
import { useRef, useState, type RefObject } from 'react'
import { Button } from '@/components/ui/button'
import type { ChatModel, FleetApi, SessionUpdate } from '@/lib/api'
import { effortLabels, modelName } from '@/lib/model-name'
import { cn } from '@/lib/utils'
import type { ModelPicker } from './ModelPicker'

export interface ModelSelectorProps {
  api: FleetApi
  /** The chosen model, or null for the workspace default. */
  model: string | null
  /** The model in use, when the server has named it. */
  resolvedLabel?: string
  disabled: boolean
  saving: boolean
  onChange: (model: string | null) => void
  /** Adds the thinking effort of the model in use. */
  effort?: { model: ChatModel; onChange: (changes: SessionUpdate) => void }
  align?: 'start' | 'end'
  /** Takes focus once a choice is made. Otherwise the trigger does. */
  returnFocus?: RefObject<HTMLElement | null>
  className?: string
}

/** Names the current model. The menu loads when it is first opened. */
export function ModelSelector(props: ModelSelectorProps) {
  const { model, resolvedLabel, disabled, saving, effort, className } = props
  const [Picker, setPicker] = useState<typeof ModelPicker>()
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState(false)
  const loadingRef = useRef(false)
  const name = resolvedLabel ?? (model ? modelName(model) : 'Workspace default')
  const level = effort?.model.effort && effortLabels[effort.model.effort]
  const label = level ? `Model: ${name}, thinking effort: ${level}` : `Model: ${name}`

  async function openPicker() {
    if (disabled || loadingRef.current) return
    loadingRef.current = true
    setLoading(true)
    setLoadError(false)
    try {
      const { ModelPicker } = await import('./ModelPicker')
      setPicker(() => ModelPicker)
    } catch {
      setLoadError(true)
    } finally {
      loadingRef.current = false
      setLoading(false)
    }
  }

  const triggerProps = {
    type: 'button',
    variant: 'ghost',
    size: 'sm',
    className: cn('h-8 min-w-0 max-w-64 shrink', className),
    'aria-label': loadError ? 'Retry opening model selector' : label,
    'aria-busy': saving || loading || undefined,
    'aria-disabled': saving || undefined,
    title: loadError ? 'Model selector could not load. Try again.' : label,
  } as const

  const content = loadError ? 'Retry models' : (
    <>
      <span className="truncate">{name}</span>
      {level && <span className="shrink-0 font-normal">{level}</span>}
    </>
  )

  if (Picker) return <Picker {...props} trigger={<Button {...triggerProps} />}>{content}</Picker>

  return (
    <Button
      {...triggerProps}
      role="combobox"
      aria-haspopup="listbox"
      aria-expanded={false}
      disabled={disabled}
      onClick={() => void openPicker()}
      onKeyDown={(event) => {
        if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
        event.preventDefault()
        void openPicker()
      }}
    >
      {content}
      <ChevronDown className="pointer-events-none size-4 text-muted-foreground" />
    </Button>
  )
}
