import { ArrowUp, Plus, Square } from 'lucide-react'
import {
  lazy, Suspense, useLayoutEffect, useRef, useState, type ComponentType, type FormEvent, type ReactNode, type RefObject,
} from 'react'
import { Button } from '@/components/ui/button'
import { Popover, PopoverTrigger } from '@/components/ui/popover'
import type { ChatModelSettings } from '@/hooks/use-chat-model'
import { useComposerMenu } from '@/hooks/use-composer-menu'
import { useFileDrop } from '@/hooks/use-file-drop'
import { useMediaQuery } from '@/hooks/use-media-query'
import type { FleetApi, ProjectFile, Session, Skill } from '@/lib/api'
import { SurfaceProvider } from '@/lib/surface-context'
import { useSurfaceLayer } from '@/lib/use-surface-layer'
import { cn } from '@/lib/utils'
import { ComposerMenu } from './ComposerMenu'
import { ModelSelector } from './ModelSelector'

// Decoration: if one cannot load, the composer works without it.
const nothing = { default: () => null }
const ComposerBeam = lazy<ComponentType<{ active: boolean }>>(() => import('./ComposerBeam').catch(() => nothing))
const ComposerSweep = lazy<ComponentType<{ onDone: () => void }>>(() => import('./ComposerSweep').catch(() => nothing))

/** Picking this model plays the rainbow sweep. */
const isFeatured = (id: string) => /\/gpt-6\.2-sol$/i.test(id)

const textSize = 'text-sm/5 pointer-coarse:text-base/6'
const control = 'row-start-3 flex min-h-8 min-w-0 items-center'

/** The model and thinking effort of a thread, saved or about to start. */
export interface ModelChoice {
  api: FleetApi
  /** The model chosen for this thread, or null for the workspace default. */
  override: string | null
  settings: Pick<ChatModelSettings, 'info' | 'unavailable' | 'saving' | 'save'>
  disabled: boolean
}

/** Gives the text its own row once it no longer fits beside the buttons, and keeps the text box as tall as its text. */
function useComposerShape(value: string, form: RefObject<HTMLFormElement | null>) {
  const line = useRef<HTMLSpanElement>(null)
  const [crowded, setCrowded] = useState(false)
  const wide = crowded || value.includes('\n')

  useLayoutEffect(() => {
    const box = form.current
    const input = box?.querySelector('textarea')
    const text = line.current
    if (!box || !input || !text) return
    const controls = Array.from(box.querySelectorAll<HTMLElement>(':scope > [data-control]'))
    const pixels = (length: string) => parseFloat(length) || 0
    function measure() {
      const { paddingLeft, paddingRight, columnGap } = getComputedStyle(box!)
      // Measure the buttons: their cells stretch once the text has its own row.
      const taken = controls.reduce((sum, cell) => sum + (cell.querySelector('button')?.offsetWidth ?? 0) + pixels(columnGap), 0)
      const room = box!.clientWidth - pixels(paddingLeft) - pixels(paddingRight) - taken
      setCrowded(room < Math.max(105, text!.offsetWidth + 10))
      input!.style.height = '0px'
      input!.style.height = `${input!.scrollHeight}px`
    }
    measure()
    const observer = new ResizeObserver(measure)
    for (const element of [box, text, ...controls]) observer.observe(element)
    return () => observer.disconnect()
  }, [form, value, wide])

  return { line, wide }
}

/** The one composer: a chat sends its next message from it, and the project page starts a thread. */
export function ChatComposer({
  label = 'Message Fleet', placeholder = 'Message Fleet…', submitLabel = 'Send', value, onValueChange, onSubmit, onStop, loading = false,
  submitDisabled = false, inputRef, skills, projectFiles = [], onPickFile, projectThreads = [], onPickThread, projectUpload, onUpload, attachments, model,
}: {
  label?: string
  placeholder?: string
  submitLabel?: string
  value: string
  onValueChange: (value: string) => void
  onSubmit: (value: string) => Promise<void>
  /** Missing when a submit cannot be stopped. */
  onStop?: () => void
  loading?: boolean
  submitDisabled?: boolean
  inputRef?: RefObject<HTMLTextAreaElement | null>
  /** The Skills in the / menu. The /names in the text pin them. */
  skills: Skill[]
  /** The project files in the @ menu. */
  projectFiles?: ProjectFile[]
  onPickFile?: (file: ProjectFile) => void
  /** The project's other threads in the @ menu. */
  projectThreads?: Session[]
  onPickThread?: (thread: Session) => void
  /** Whether uploads go to the project. */
  projectUpload?: boolean
  /** Missing while uploads are not accepted. */
  onUpload?: (files: File[]) => void
  attachments?: ReactNode
  model?: ModelChoice
}) {
  const ownTextarea = useRef<HTMLTextAreaElement>(null)
  const textarea = inputRef ?? ownTextarea
  const form = useRef<HTMLFormElement>(null)
  const filePicker = useRef<HTMLInputElement>(null)
  const [sweep, setSweep] = useState(0)
  const { level, surfaceClass } = useSurfaceLayer(1, 2)
  const { line, wide } = useComposerShape(value, form)
  const drop = useFileDrop(onUpload)
  const menu = useComposerMenu({
    value, onValueChange, textarea, skills, projectFiles, onPickFile, projectThreads, onPickThread, projectUpload,
    onBrowse: onUpload && (() => filePicker.current?.click()),
  })
  const text = value.trim()

  function submit(event: FormEvent) {
    event.preventDefault()
    if (!text || loading || submitDisabled) return
    menu.close()
    void onSubmit(text)
    textarea.current?.focus({ preventScroll: true })
  }

  return (
    <SurfaceProvider value={level}>
      <Popover
        open={menu.open}
        onOpenChange={(next, { event, reason }) => {
          if (next) {
            menu.browse()
            return
          }
          // The text box keeps focus while the menu is open, so a press or focus there is not outside.
          const target = { 'outside-press': event.target, 'focus-out': document.activeElement }[reason as string]
          if (!(target instanceof Node && form.current?.contains(target))) menu.close()
        }}
      >
        <form
          ref={form}
          data-slot="composer"
          data-surface={level}
          onSubmit={submit}
          {...drop.handlers}
          className={cn(
            'relative isolate grid w-full min-w-0 grid-cols-[auto_minmax(0,1fr)_auto_auto] items-end gap-x-1 rounded-full border p-1.5 transition-colors duration-80 focus-within:border-brand has-[>[data-files]:not(:empty)]:rounded-3xl motion-reduce:transition-none',
            wide && 'grid-cols-[auto_minmax(0,1fr)_auto] gap-y-1 rounded-3xl',
            surfaceClass,
            drop.dragging && 'border-brand',
          )}
        >
          <ComposerEffects loading={loading} sweep={sweep} onSwept={() => setSweep(0)} />
          {/* Measures the text on one line. Drawn by CSS, so the page holds the text once. */}
          <span
            ref={line} aria-hidden="true" data-text={value || placeholder}
            className={cn('pointer-events-none invisible absolute left-0 max-w-full overflow-hidden whitespace-pre after:content-[attr(data-text)]', textSize)}
          />
          <div data-files="" className="col-span-full row-start-1 flex min-w-0 flex-col gap-1 p-1 pb-0 empty:hidden">{attachments}</div>
          <input
            ref={filePicker} type="file" multiple hidden aria-label="Attach workspace files"
            onChange={(event) => {
              const files = Array.from(event.currentTarget.files ?? [])
              event.currentTarget.value = ''
              onUpload?.(files)
            }}
          />
          <div data-control="add" className={cn(control, 'col-start-1')}>
            <PopoverTrigger render={<Button type="button" variant="ghost" size="icon" aria-label="Add to chat" className="pointer-coarse:size-11" />}>
              <Plus aria-hidden="true" />
            </PopoverTrigger>
          </div>
          <ComposerText
            ref={textarea} label={label} placeholder={placeholder} value={value} wide={wide} menu={menu}
            onValueChange={onValueChange} onSend={() => form.current?.requestSubmit()}
          />
          {model && (
            <div data-control="model" className={cn(control, wide ? 'col-start-2' : 'col-start-3')}>
              <ComposerModel {...model} align={wide ? 'start' : 'end'} returnFocus={textarea} onFeatured={() => setSweep((count) => count + 1)} />
            </div>
          )}
          <div data-control="send" className={cn(control, wide ? 'col-start-3' : 'col-start-4')}>
            <SendButton label={submitLabel} loading={loading} disabled={!text || submitDisabled} onStop={onStop} />
          </div>
        </form>
        {menu.open && <ComposerMenu {...menu.popup} anchor={form} />}
      </Popover>
    </SurfaceProvider>
  )
}

function ComposerText({ ref, label, placeholder, value, wide, menu, onValueChange, onSend }: {
  ref: RefObject<HTMLTextAreaElement | null>
  label: string
  placeholder: string
  value: string
  wide: boolean
  menu: ReturnType<typeof useComposerMenu>
  onValueChange: (value: string) => void
  onSend: () => void
}) {
  return (
    <textarea
      ref={ref}
      rows={1}
      value={value}
      placeholder={placeholder}
      aria-label={label}
      aria-autocomplete="list"
      aria-controls={menu.open ? menu.popup.id : undefined}
      aria-activedescendant={menu.active?.id}
      onChange={(event) => {
        onValueChange(event.currentTarget.value)
        if (!('isComposing' in event.nativeEvent && event.nativeEvent.isComposing)) menu.edited(event.currentTarget.selectionStart)
      }}
      onCompositionEnd={(event) => menu.edited(event.currentTarget.selectionStart)}
      onSelect={(event) => menu.moved(event.currentTarget.selectionStart, event.currentTarget.selectionEnd)}
      onKeyDown={(event) => {
        // Safari reports the Enter that ends a composition only through its key code.
        if (event.nativeEvent.isComposing || event.keyCode === 229) return
        if (menu.handleKey(event)) event.preventDefault()
        else if (event.key === 'Enter' && !event.shiftKey) {
          event.preventDefault()
          onSend()
        }
      }}
      className={cn(
        'col-start-2 row-start-3 block max-h-[calc(6lh+0.75rem)] min-h-8 w-full min-w-0 resize-none overflow-y-auto bg-transparent px-1 py-1.5 wrap-anywhere text-foreground outline-none placeholder:text-muted-foreground pointer-coarse:min-h-11 pointer-coarse:py-2.5',
        textSize,
        wide && 'col-span-full col-start-1 row-start-2 px-2.5',
      )}
    />
  )
}

function ComposerEffects({ loading, sweep, onSwept }: { loading: boolean; sweep: number; onSwept: () => void }) {
  const stillMotion = useMediaQuery('(prefers-reduced-motion: reduce)')
  // The beam stays after its first turn, so that it can fade out.
  const [worked, setWorked] = useState(loading)
  if (loading && !worked) setWorked(true)
  if (stillMotion) return null
  return (
    <Suspense fallback={null}>
      {worked && <ComposerBeam active={loading} />}
      {sweep > 0 && <ComposerSweep key={sweep} onDone={onSwept} />}
    </Suspense>
  )
}

function SendButton({ label, loading, disabled, onStop }: { label: string; loading: boolean; disabled: boolean; onStop?: () => void }) {
  return (
    <Button
      type={loading ? 'button' : 'submit'}
      size="icon"
      variant={loading ? 'outline' : 'default'}
      disabled={loading ? !onStop : disabled}
      aria-label={loading ? 'Stop' : label}
      onClick={(event) => {
        if (!loading) return
        // Stopping can switch the button back to submit during the same click.
        event.preventDefault()
        onStop?.()
      }}
      className="pointer-coarse:size-11"
    >
      <span aria-hidden="true" data-loading={loading || undefined} className="group/action grid place-items-center">
        <ArrowUp className="col-start-1 row-start-1 transition-[scale,opacity] duration-150 group-data-loading/action:scale-75 group-data-loading/action:opacity-0 motion-reduce:transition-none" />
        <Square className="col-start-1 row-start-1 scale-75 opacity-0 transition-[scale,opacity] duration-150 group-data-loading/action:scale-100 group-data-loading/action:opacity-100 motion-reduce:transition-none" />
      </span>
    </Button>
  )
}

function ComposerModel({ api, override, settings: { info, unavailable, saving, save }, disabled, align, returnFocus, onFeatured }: ModelChoice & {
  align: 'start' | 'end'
  returnFocus: RefObject<HTMLElement | null>
  onFeatured: () => void
}) {
  const fallback = unavailable ? 'Model unavailable' : 'Loading model…'
  return (
    <ModelSelector
      api={api} model={override} resolvedLabel={info?.label ?? (override ? undefined : fallback)} disabled={disabled} saving={saving}
      effort={info && !unavailable ? { model: info, onChange: (changes) => void save(changes) } : undefined}
      align={align} returnFocus={returnFocus} className="text-muted-foreground pointer-coarse:h-11"
      onChange={(model) => {
        void save({ model_override: model })
        if (model && isFeatured(model)) onFeatured()
      }}
    />
  )
}
