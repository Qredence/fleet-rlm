import { useId, useRef, useState, type ReactNode } from 'react'
import { SettingRow } from '@/components/agent/SettingRow'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Field, FieldDescription, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger } from '@/components/ui/select'
import type { Account } from '@/hooks/use-account'
import { errorMessage, type AccountModels, type AccountView, type FleetApi, type LLMProviderView } from '@/lib/api'
import { addProviderRoleOptions } from '@/lib/provider-models'

const NONE = 'none'
const roles = [
  { role: 'llm_model', label: 'Primary model', description: 'Plans the work and writes the answer.', none: null },
  { role: 'sub_llm_model', label: 'Sub-model', description: 'Handles smaller reading tasks for the primary model.', none: 'Same as the primary model' },
  {
    role: 'decision_model', label: 'Decision model', none: 'Off',
    description: 'Picks Skills and updates memory. Needs a TypeSafe provider. When off, you pick Skills yourself and memory isn’t updated.',
  },
] as const

/** The model a user has chosen for each role, from the providers they added. */
export function OwnModels({ models, providers, disabled, onChange, onOpenProviders }: {
  models: AccountModels
  /** Null until they load. */
  providers: LLMProviderView[] | null
  disabled: boolean
  onChange: (changes: Partial<AccountModels>) => void
  onOpenProviders: () => void
}) {
  const choices = roles.map((item) => {
    const options = new Map<string, string>()
    for (const provider of providers ?? []) addProviderRoleOptions(options, provider, item.role === 'decision_model')
    const current = models[item.role]
    if (current && !options.has(current)) options.set(current, current)
    return { ...item, options, current }
  })
  return (
    <FieldGroup>
      <div>
        <h3 className="text-sm font-medium">Your models</h3>
        <p className="text-xs text-muted-foreground">Fleet uses these with your own provider keys.</p>
      </div>
      {providers && !choices[0].options.size && (
        <Alert role="status" className="flex flex-wrap items-center justify-between gap-2">
          <AlertDescription>Add a model provider and fetch its models first.</AlertDescription>
          <Button type="button" size="sm" variant="outline" onClick={onOpenProviders}>Open Providers</Button>
        </Alert>
      )}
      <FieldGroup className="gap-0">
        {choices.map(({ role, label, description, none, options, current }) => (
          <SettingRow key={role} id={`own-${role}`} label={label} description={description}>
            <Select
              disabled={disabled || !options.size}
              value={current ?? (none ? NONE : '')}
              onValueChange={(value) => onChange({ [role]: value === NONE ? null : value })}
            >
              <SelectTrigger id={`own-${role}`} aria-label={label} placeholder="Choose a model" className="w-56 max-w-full" />
              <SelectContent><SelectGroup>
                {[...(none ? [[NONE, none]] : []), ...options].map(([value, title], index) => (
                  <SelectItem key={value} value={value} index={index}>{title}</SelectItem>
                ))}
              </SelectGroup></SelectContent>
            </Select>
          </SettingRow>
        ))}
      </FieldGroup>
    </FieldGroup>
  )
}

/** Enters, replaces or removes a key. A saved key is never shown again, only its hint. */
function KeySetting({ label, description, service, hint, canStore, api, removal, onChanged }: {
  label: string
  description: ReactNode
  service: 'daytona' | 'tavily'
  hint: string | null
  canStore: boolean
  api: FleetApi
  /** What removing the key does. */
  removal: string
  onChanged: (account: AccountView) => void
}) {
  const id = useId()
  const input = useRef<HTMLInputElement>(null)
  const [key, setKey] = useState('')
  const [busy, setBusy] = useState<'save' | 'remove' | null>(null)
  const [error, setError] = useState('')
  const [removing, setRemoving] = useState(false)
  const secure = window.isSecureContext
  const blocked = !canStore
    ? 'This server can’t store keys yet. Ask your administrator to set FLEET_CREDENTIALS_ENCRYPTION_KEY.'
    : secure ? '' : 'Open Fleet over HTTPS to enter a key.'

  async function change(kind: 'save' | 'remove') {
    if (busy || (kind === 'save' && !key.trim())) return
    setBusy(kind)
    setError('')
    try {
      onChanged(kind === 'save' ? await api.saveAccountKey(service, key.trim()) : await api.deleteAccountKey(service))
      setKey('')
      setRemoving(false)
    } catch (failure) {
      setError(errorMessage(failure))
      setRemoving(false)
    } finally {
      setBusy(null)
    }
  }

  return (
    <>
      <Field className="border-b border-border/60 py-4 last:border-b-0">
        <FieldLabel htmlFor={id}>{label}</FieldLabel>
        <FieldDescription id={`${id}-description`}>{description}{blocked && <span className="block">{blocked}</span>}</FieldDescription>
        <div className="flex max-w-full flex-wrap items-center gap-2">
          <Input
            ref={input} id={id} type="password" autoComplete="new-password" spellCheck={false} className="w-80 max-w-full"
            aria-describedby={`${id}-description${error ? ` ${id}-error` : ''}`} aria-invalid={Boolean(error) || undefined}
            placeholder={hint ? `Saved (${hint})` : 'Paste your key'} disabled={Boolean(blocked) || busy !== null}
            value={key} onChange={(event) => { setKey(event.target.value); setError('') }}
            onKeyDown={(event) => {
              if (event.key !== 'Enter') return
              // The dialog around this is one form, and Enter would submit it.
              event.preventDefault()
              void change('save')
            }}
          />
          <Button type="button" variant="outline" disabled={busy !== null || !key.trim()} onClick={() => void change('save')}>
            {busy === 'save' ? 'Checking…' : hint ? 'Replace' : 'Save'}
          </Button>
          {hint && (
            <Button type="button" variant="ghost" disabled={busy !== null} aria-label={`Remove ${label}`} onClick={() => setRemoving(true)}>
              Remove
            </Button>
          )}
        </div>
        {error && <Alert variant="destructive" id={`${id}-error`}><AlertDescription>{error}</AlertDescription></Alert>}
      </Field>
      <AlertDialog open={removing} onOpenChange={(open) => { if (!busy) setRemoving(open) }}>
        <AlertDialogContent finalFocus={input}>
          <AlertDialogHeader>
            <AlertDialogTitle>Remove {label}?</AlertDialogTitle>
            <AlertDialogDescription>{removal}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy !== null}>Cancel</AlertDialogCancel>
            <AlertDialogAction disabled={busy !== null} onClick={() => void change('remove')}>
              {busy === 'remove' ? 'Removing…' : 'Remove key'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

export function WebResearchKey({ api, account, view }: { api: FleetApi; account: Account; view: AccountView }) {
  return (
    <KeySetting
      label="Tavily key" service="tavily" hint={view.tavily_key_hint} canStore={view.can_store_keys} api={api}
      description="Optional. Turns on web research." removal="Web research stops working until you add a key again."
      onChanged={account.update}
    />
  )
}

const imageStates = {
  building: { label: 'Building', text: 'Daytona is building it in your account. This takes several minutes, and you can close Settings.' },
  ready: { label: 'Ready', text: 'Your threads run in sandboxes made from this image.' },
  failed: { label: 'Not ready', text: 'Fleet could not get the image ready.' },
  outdated: { label: 'Out of date', text: 'This version of Fleet needs a new image.' },
} as const

/** The user's Daytona key, and the image that Fleet builds with it. */
export function OwnSandbox({ api, account, view }: { api: FleetApi; account: Account; view: AccountView }) {
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState('')
  const image = view.sandbox_image
  const state = image && imageStates[image.status]

  async function build() {
    setStarting(true)
    setError('')
    try {
      account.update(await api.buildSandboxImage())
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setStarting(false)
    }
  }

  return (
    <FieldGroup className="gap-0">
      <KeySetting
        label="Daytona key" service="daytona" hint={view.daytona_key_hint} canStore={view.can_store_keys} api={api}
        description={<>
          Create one at app.daytona.com with these permissions: <code>write:sandboxes</code>, <code>delete:sandboxes</code>,{' '}
          <code>write:images</code>, <code>delete:images</code>.
        </>}
        removal="Fleet deletes your sandboxes and can’t run threads until you add a key again. Your threads and saved files stay."
        onChanged={account.update}
      />
      {view.daytona_key_hint && (
        <SettingRow label="Sandbox image" description={<span role="status">{state?.text ?? 'Fleet has not built it yet.'}</span>}>
          <div className="flex items-center gap-2">
            {state && <Badge variant={image.status === 'ready' ? 'default' : image.status === 'failed' ? 'destructive' : 'secondary'}>{state.label}</Badge>}
            {image?.status !== 'building' && (
              <Button type="button" variant="outline" disabled={starting} onClick={() => void build()}>
                {starting ? 'Asking Daytona…' : image?.status === 'ready' ? 'Check again' : 'Build image'}
              </Button>
            )}
          </div>
        </SettingRow>
      )}
      {(error || image?.error) && (
        <Alert variant="destructive"><AlertDescription className="[overflow-wrap:anywhere]">{error || image?.error}</AlertDescription></Alert>
      )}
    </FieldGroup>
  )
}
