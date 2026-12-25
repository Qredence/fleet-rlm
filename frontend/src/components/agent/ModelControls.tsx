import { Brain } from 'lucide-react'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/select'
import type { ChatModelSettings } from '@/hooks/use-chat-model'
import type { ChatModel, FleetApi, ReasoningEffort, SessionUpdate } from '@/lib/api'
import { ModelSelector } from './ModelSelector'

const effortLabels: Record<ReasoningEffort | 'default', string> = {
  default: 'Default', none: 'None', minimal: 'Minimal', low: 'Low', medium: 'Medium',
  high: 'High', xhigh: 'Extra high', max: 'Max',
}

/** Thinking effort and model for a thread, saved or about to start. */
export function ModelControls({ api, override, model, disabled }: {
  api: FleetApi
  /** The model chosen for this thread, or null for the workspace default. */
  override: string | null
  model: Pick<ChatModelSettings, 'info' | 'unavailable' | 'saving' | 'save'>
  disabled: boolean
}) {
  const { info, unavailable, saving, save } = model
  const fallbackLabel = unavailable ? 'Model unavailable' : 'Loading model…'
  return (
    <div className="flex min-w-0 items-center gap-1">
      {info && !unavailable && info.efforts.length > 0 && <EffortSelect model={info} disabled={disabled} onChange={save} />}
      <ModelSelector
        api={api} model={override} disabled={disabled} saving={saving}
        resolvedLabel={info?.label ?? (override ? undefined : fallbackLabel)}
        onChange={(choice) => {
          if (choice !== override) void save({ model_override: choice })
        }}
      />
    </div>
  )
}

function EffortSelect({ model, disabled, onChange }: {
  model: ChatModel
  disabled: boolean
  onChange: (changes: SessionUpdate) => Promise<void>
}) {
  const current = model.effort ?? 'default'
  const label = `Thinking effort: ${effortLabels[current]}`
  return (
    <Select value={current} disabled={disabled} onValueChange={(value) => {
      const effort = model.efforts.find((item) => item === value)
      if (value === 'default') void onChange({ reasoning_override: null })
      else if (effort) void onChange({ reasoning_override: { model: model.id, effort } })
    }}>
      <SelectTrigger
        icon={Brain}
        variant="borderless"
        size="compact"
        aria-label={label}
        title={label}
        className="h-8 min-w-0 max-w-28 text-xs"
      />
      <SelectContent>
        <SelectItem index={0} value="default">Default</SelectItem>
        {model.efforts.map((effort, index) => (
          <SelectItem key={effort} index={index + 1} value={effort}>{effortLabels[effort]}</SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
