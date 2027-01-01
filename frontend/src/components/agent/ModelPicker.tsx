import { Settings2 } from 'lucide-react'
import { useEffect, useRef, useState, type ReactElement, type ReactNode } from 'react'
import { Button } from '@/components/ui/button'
import {
  Combobox, ComboboxCollection, ComboboxContent, ComboboxEmpty, ComboboxInput, ComboboxItem, ComboboxList, ComboboxTrigger,
} from '@/components/ui/combobox'
import { Slider } from '@/components/ui/slider'
import type { ChatModel, LLMProviderDialect, ModelCatalog, SessionUpdate } from '@/lib/api'
import { effortLabels, modelName } from '@/lib/model-name'
import type { ModelSelectorProps } from './ModelSelector'
import { ProviderLogo } from './ProviderLogo'
import { RowHighlight } from './RowHighlight'

interface ModelOption {
  value: string
  label: string
  provider: string
  dialect?: LLMProviderDialect | null
}

function modelOptions(catalog: ModelCatalog | null, pinned: string | null, current?: ChatModel): ModelOption[] {
  const options = [
    { value: '', label: 'Workspace default', provider: catalog ? modelName(catalog.workspace_default) : '' },
    ...(catalog?.models ?? [])
      .filter(({ id, role, dialect }) =>
        role !== 'decision' && dialect !== 'typesafe' && (id !== catalog?.workspace_default || id === pinned),
      )
      .map(({ id, ...item }) => ({ value: id, ...item })),
  ]
  if (current && current.id === pinned && options.every(({ value }) => value !== pinned)) {
    options.push({ value: pinned, label: current.label, provider: '' })
  }
  return options
}

export function ModelPicker({ api, model, disabled, saving, onChange, effort, align = 'end', returnFocus, trigger, children }: ModelSelectorProps & {
  trigger: ReactElement
  children: ReactNode
}) {
  const [open, setOpen] = useState(!disabled)
  const [catalog, setCatalog] = useState<ModelCatalog | null>(null)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const chose = useRef(false)
  const list = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const request = new AbortController()
    void api.listModels(request.signal).then((result) => {
      if (!request.signal.aborted) setCatalog(result)
    }).catch(() => {
      if (!request.signal.aborted) setFailed(true)
    })
    return () => request.abort()
  }, [api, attempt, open])

  // The list can arrive after the menu opens. Its rows learn which one is selected a render later.
  const listed = open && catalog !== null
  useEffect(() => {
    if (!listed) return
    const frame = requestAnimationFrame(() => {
      list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'center' })
    })
    return () => cancelAnimationFrame(frame)
  }, [listed])

  function changeEffort(changes: SessionUpdate) {
    chose.current = true
    effort?.onChange(changes)
  }

  const options = modelOptions(catalog, model, effort?.model)
  const selection = options.find(({ value }) => value === (model ?? '')) ?? null
  const unavailableOverride = catalog && !selection ? model : null

  return (
    <Combobox<ModelOption>
      items={options}
      value={selection}
      open={open}
      disabled={disabled}
      itemToStringLabel={({ label, provider }) => `${label} ${provider}`}
      itemToStringValue={(item) => item.value}
      isItemEqualToValue={(item, value) => item.value === value.value}
      onOpenChange={(next) => {
        if (next && saving) return
        if (next) {
          // The last list stays while a new one loads.
          chose.current = false
          setFailed(false)
        }
        setOpen(next)
      }}
      onValueChange={(item) => {
        if (!item) return
        chose.current = true
        if (item.value !== (model ?? '')) onChange(item.value || null)
      }}
    >
      <ComboboxTrigger render={trigger}>
        {children}
      </ComboboxTrigger>
      <ComboboxContent
        side="top" align={align} sideOffset={14} finalFocus={() => (chose.current && returnFocus?.current) || true}
        className="flex w-84 min-w-0 flex-col"
      >
        <ComboboxInput aria-label="Search models" placeholder="Search models…" showTrigger={false} className="shrink-0" />
        <ComboboxEmpty>No matching models</ComboboxEmpty>
        <ComboboxList ref={list} className="max-h-72 min-h-0">
          <RowHighlight rows={['[data-highlighted]', '[aria-selected="true"]']}>
            <ComboboxCollection>
              {(item: ModelOption) => <ModelRow key={item.value} item={item} />}
            </ComboboxCollection>
          </RowHighlight>
        </ComboboxList>
        {effort && effort.model.efforts.length > 0 && <EffortChoice model={effort.model} disabled={saving} onChange={changeEffort} />}
        {unavailableOverride && (
          <div role="status" className="flex min-h-10 shrink-0 items-center justify-between gap-2 border-t px-3 py-1.5 text-xs text-muted-foreground">
            <span className="min-w-0 truncate" title={unavailableOverride}>
              {modelName(unavailableOverride)} is unavailable.
            </span>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={saving}
              onClick={() => {
                chose.current = true
                onChange(null)
                setOpen(false)
              }}
            >
              Reset to default
            </Button>
          </div>
        )}
        {(failed || options.length <= 1) && (
          <div role="status" className="flex min-h-10 shrink-0 items-center justify-between gap-2 border-t px-3 py-1.5 text-xs text-muted-foreground">
            {failed ? (
              <>
                The model list could not load.
                <Button type="button" variant="ghost" size="xs" onClick={() => {
                  setFailed(false)
                  setAttempt((value) => value + 1)
                }}>Retry</Button>
              </>
            ) : catalog ? 'Only the workspace default is available.' : (
              <span className="shimmer motion-reduce:shimmer-none">Loading models…</span>
            )}
          </div>
        )}
      </ComboboxContent>
    </Combobox>
  )
}

function ModelRow({ item }: { item: ModelOption }) {
  const { label, provider, dialect } = item
  return (
    <ComboboxItem
      value={item} title={provider ? `${label} · ${provider}` : label}
      className="h-10 px-2 py-0 text-xs data-highlighted:bg-transparent pointer-coarse:h-11 [&>.absolute]:hidden"
    >
      {dialect ? <ProviderLogo dialect={dialect} provider={provider} /> : (
        <span aria-hidden="true" className="grid size-5 shrink-0 place-items-center text-muted-foreground"><Settings2 /></span>
      )}
      <span className="min-w-0 truncate font-medium">{label}</span>
      <span className="min-w-12 flex-1 truncate text-muted-foreground">{provider}</span>
    </ComboboxItem>
  )
}

function EffortChoice({ model, disabled, onChange }: {
  model: ChatModel
  disabled: boolean
  onChange: (changes: SessionUpdate) => void
}) {
  const committedIndex = model.effort ? Math.max(0, model.efforts.indexOf(model.effort) + 1) : 0
  const draftKey = `${model.id}:${model.effort ?? 'default'}`
  const [draft, setDraft] = useState<{ key: string; index: number } | null>(null)
  const [prevDisabled, setPrevDisabled] = useState(disabled)
  if (prevDisabled !== disabled) {
    setPrevDisabled(disabled)
    if (!disabled) setDraft(null)
  }
  const value = draft?.key === draftKey ? draft.index : committedIndex

  function commit(index: number) {
    if (index === committedIndex) {
      setDraft(null)
      return
    }
    setDraft({ key: draftKey, index })
    if (index === 0) {
      onChange({ reasoning_override: null })
      return
    }
    const effort = model.efforts[index - 1]
    if (effort) onChange({ reasoning_override: { model: model.id, effort } })
  }

  return (
    <div className="shrink-0 border-t p-2">
      <Slider
        variant="pips"
        label="Thinking effort"
        busy={disabled}
        className="bg-background"
        value={value}
        min={0}
        max={model.efforts.length}
        step={1}
        formatValue={(index) => {
          const effort = index > 0 ? model.efforts[index - 1] : undefined
          return effort ? effortLabels[effort] : 'Default'
        }}
        onChange={(index) => setDraft({ key: draftKey, index })}
        onValueCommit={commit}
        onValueCancel={() => setDraft(null)}
      />
    </div>
  )
}
