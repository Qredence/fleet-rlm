import {
  CheckCircle2,
  Eye,
  EyeOff,
  KeyRound,
  Pencil,
  PlugZap,
  Plus,
  RefreshCw,
  ShieldAlert,
  Trash2,
} from 'lucide-react'
import { useEffect, useId, useRef, useState } from 'react'
import { ModelCombobox } from '@/components/agent/ModelCombobox'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  CodeBlock,
  CodeBlockActions,
  CodeBlockContent,
  CodeBlockCopyButton,
  CodeBlockHeader,
  CodeBlockTitle,
} from '@/components/ui/code-block'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Field, FieldDescription, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupInput,
} from '@/components/ui/input-group'
import { ScrollArea } from '@/components/ui/scroll-area'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import {
  errorMessage,
  providerFormMode,
  type FleetApi,
  type LLMProviderApiMode,
  type LLMProviderCredentialSource,
  type LLMProviderDialect,
  type ProviderDialectView,
  type LLMProviderModelItem,
  type LLMProviderView,
} from '@/lib/api'
import { typeClass } from '@/lib/type-scale'
import { formatTimestamp } from '@/lib/relative-time'

const API_MODE_LABEL: Record<LLMProviderApiMode, string> = {
  auto: 'Auto',
  chat: 'Chat Completions',
  responses: 'Responses API',
}

const NO_ENCRYPTION = 'This server can’t store keys yet. Ask your administrator to set FLEET_CREDENTIALS_ENCRYPTION_KEY.'

const FERNET_KEY_SNIPPET =
  'uv run python -c "from cryptography.fernet import Fernet; print(\'FLEET_CREDENTIALS_ENCRYPTION_KEY=\' + Fernet.generate_key().decode())"'

interface ProviderFormBodyProps {
  /** Users with their own keys keep to hosted providers at their official address. */
  personal: boolean
  dialects: ProviderDialectView[]
  api: FleetApi
  editing: LLMProviderView | null
  encryptionConfigured: boolean
  allowPrivateEndpoints: boolean
  neonAiGatewayConfigured: boolean
  neonAiGatewayHost: string | null
  onCancel: () => void
  onSaved: (saved: LLMProviderView, isEdit: boolean, refreshError?: string) => void
}

function safeHttpsUrl(value: string | null | undefined): string | null {
  if (!value) return null
  try {
    const parsed = new URL(value)
    return parsed.protocol === 'https:' ? parsed.href : null
  } catch {
    return null
  }
}

function initialCredentialSource(
  editing: LLMProviderView | null,
  dialect: LLMProviderDialect,
): LLMProviderCredentialSource {
  if (editing?.credential_source) return editing.credential_source
  return dialect === 'neon_ai_gateway' ? 'branch_env' : 'explicit'
}

function preferredProbeModel(models: LLMProviderModelItem[]): string | null {
  return models.find((item) => item.role !== 'decision')?.id ?? models[0]?.id ?? null
}

function buildProbeRequest(params: {
  editing: LLMProviderView | null
  dialect: LLMProviderDialect
  credentialSource: LLMProviderCredentialSource
  apiMode: LLMProviderApiMode
  baseUrl: string
  apiKey: string
  clearSavedKey: boolean
  isBranchEnv: boolean
}) {
  const reuseSaved = Boolean(params.editing && !params.clearSavedKey && !params.apiKey)
  return {
    provider_id: reuseSaved ? params.editing!.id : null,
    dialect: params.dialect,
    credential_source: params.credentialSource,
    api_mode: params.apiMode,
    base_url: params.isBranchEnv ? null : params.baseUrl || null,
    api_key: params.isBranchEnv || params.clearSavedKey ? null : params.apiKey || null,
  }
}

function validateProviderFields(params: {
  name: string
  dialect: LLMProviderDialect
  credentialSource: LLMProviderCredentialSource
  baseUrl: string
  apiKey: string
  label: string
  requiresBaseUrl: boolean
  needsNewKey: boolean
  encryptionConfigured: boolean
  secureContext: boolean
}): { message: string; field: 'name' | 'base_url' | 'api_key' } | null {
  if (!params.name) return { message: 'Enter a provider display name.', field: 'name' }
  if (params.credentialSource === 'branch_env') return null
  if (params.requiresBaseUrl && !params.baseUrl) {
    return {
      message:
        params.dialect === 'neon_ai_gateway'
          ? 'Enter the Neon AI Gateway branch host URL or use Branch environment credentials.'
          : 'Base URL is required for OpenAI-compatible gateways.',
      field: 'base_url',
    }
  }
  if (params.apiKey && !params.encryptionConfigured) {
    return {
      message:
        'Cannot save an API key while FLEET_CREDENTIALS_ENCRYPTION_KEY is unset on the backend.',
      field: 'api_key',
    }
  }
  if (params.needsNewKey && !params.apiKey) {
    return {
      message: !params.encryptionConfigured
        ? `${params.label} requires an API key. Set FLEET_CREDENTIALS_ENCRYPTION_KEY on the backend first.`
        : params.secureContext
          ? `${params.label} requires an API key.`
          : 'Open Fleet over HTTPS to enter an API key.',
      field: 'api_key',
    }
  }
  return null
}

function NeonCredentialSourceField({
  formId,
  credentialSource,
  disabled = false,
  neonAiGatewayConfigured,
  neonAiGatewayHost,
  onChange,
}: {
  formId: string
  credentialSource: LLMProviderCredentialSource
  disabled?: boolean
  neonAiGatewayConfigured: boolean
  neonAiGatewayHost: string | null
  onChange: (next: LLMProviderCredentialSource) => void
}) {
  return (
    <Field>
      <FieldLabel htmlFor={`${formId}-credential-source`}>Credential source</FieldLabel>
      <Select
        disabled={disabled}
        value={credentialSource}
        onValueChange={(value) => onChange((value || 'branch_env') as LLMProviderCredentialSource)}
      >
        <SelectTrigger
          id={`${formId}-credential-source`}
          aria-label="Neon AI Gateway credential source"
          placeholder="Select credential source"
        />
        <SelectContent>
          <SelectItem index={0} value="branch_env">
            Branch environment (NEON_AI_GATEWAY_*)
          </SelectItem>
          <SelectItem index={1} value="explicit">
            Explicit URL &amp; token (stored encrypted)
          </SelectItem>
        </SelectContent>
      </Select>
      <FieldDescription>
        {credentialSource === 'branch_env'
          ? neonAiGatewayConfigured
            ? `Fork-safe · Uses ${neonAiGatewayHost ?? 'branch env'} with no encryption key required.`
            : 'Fork-safe · Set NEON_AI_GATEWAY_BASE_URL and NEON_AI_GATEWAY_TOKEN in backend .env.'
          : 'Stored encrypted in Postgres; copied when forking Neon branches.'}
      </FieldDescription>
    </Field>
  )
}

function ProviderFormBody({
  personal,
  dialects,
  api,
  editing,
  encryptionConfigured,
  allowPrivateEndpoints,
  neonAiGatewayConfigured,
  neonAiGatewayHost,
  onCancel,
  onSaved,
}: ProviderFormBodyProps) {
  const formId = useId()
  const presetFor = (id: LLMProviderDialect) => dialects.find(item => item.dialect === id)!
  const initialDialect: LLMProviderDialect = editing?.dialect ?? 'openai'
  const initialPreset = presetFor(initialDialect)

  const [name, setName] = useState(editing?.name ?? '')
  const [dialect, setDialect] = useState<LLMProviderDialect>(initialDialect)
  const [credentialSource, setCredentialSource] = useState<LLMProviderCredentialSource>(
    () => initialCredentialSource(editing, initialDialect),
  )
  const [selectedMode, setApiMode] = useState<LLMProviderApiMode | undefined>()
  const preset = presetFor(dialect)
  const isNeon = dialect === 'neon_ai_gateway'
  const isBranchEnv = isNeon && credentialSource === 'branch_env'
  const requiresApiKey = preset.requires_api_key || (isNeon && !isBranchEnv)
  const requiresBaseUrl = preset.requires_base_url || isNeon
  const hasSavedKey = editing?.has_api_key && editing.credential_source !== 'branch_env'
  const { display: apiMode, update: changedMode } = providerFormMode(preset, editing, selectedMode)
  const [baseUrl, setBaseUrl] = useState(editing?.base_url ?? (personal ? null : initialPreset.default_base_url) ?? '')
  const [apiKey, setApiKey] = useState('')
  const [showKey, setShowKey] = useState(false)
  const [clearSavedKey, setClearSavedKey] = useState(false)
  const [defaultModel, setDefaultModel] = useState(editing?.default_model ?? '')

  const [testedConnection, setTestedConnection] = useState<string | null>(null)
  const connection = JSON.stringify([
    dialect,
    credentialSource,
    apiMode,
    isBranchEnv ? '' : baseUrl.trim(),
    isBranchEnv ? '' : apiKey.trim(),
    isBranchEnv ? false : clearSavedKey,
  ])
  const probeSeq = useRef(0)
  const [probing, setProbing] = useState(false)
  const [probeModels, setProbeModels] = useState<LLMProviderModelItem[]>(
    editing?.cached_models ?? [],
  )
  const [probeMessage, setProbeMessage] = useState('')
  const [probeError, setProbeError] = useState('')
  const [probeRecoveryUrl, setProbeRecoveryUrl] = useState<string | null>(null)

  const [submitting, setSubmitting] = useState(false)
  const [formError, setFormError] = useState('')
  const [invalidField, setInvalidField] = useState<'name' | 'base_url' | 'api_key' | null>(null)

  useEffect(() => () => {
    probeSeq.current += 1
  }, [])

  const secureContext = window.isSecureContext
  const apiKeyDisabled = clearSavedKey || !encryptionConfigured || !secureContext
  const insecureKeyMessage = 'Open Fleet over HTTPS to enter an API key.'

  function resetProbeState() {
    probeSeq.current += 1
    setProbing(false)
    setProbeModels([])
    setProbeMessage('')
    setProbeError('')
    setProbeRecoveryUrl(null)
    setTestedConnection(null)
    setFormError('')
    setInvalidField(null)
  }

  function handleDialectChange(nextDialect: LLMProviderDialect) {
    if (nextDialect === dialect) return
    const prevPreset = presetFor(dialect)
    const nextPreset = presetFor(nextDialect)
    setClearSavedKey(false)
    setDialect(nextDialect)
    setCredentialSource(nextDialect === 'neon_ai_gateway' ? 'branch_env' : 'explicit')
    setApiMode(undefined)
    if (!personal && (!baseUrl.trim() || baseUrl.trim() === prevPreset.default_base_url)) {
      setBaseUrl(nextPreset.default_base_url ?? '')
    }
    setDefaultModel(editing && nextDialect === editing.dialect ? (editing.default_model ?? '') : '')
    resetProbeState()
  }

  function handleCredentialSourceChange(nextSource: LLMProviderCredentialSource) {
    if (nextSource === credentialSource) return
    setCredentialSource(nextSource)
    resetProbeState()
  }

  function applyProbeResult(
    result: Awaited<ReturnType<FleetApi['probeProvider']>>,
    probeConnection: string,
  ) {
    if (!result.ok) {
      setProbeError(result.error || 'Provider endpoint test failed.')
      setProbeRecoveryUrl(safeHttpsUrl(result.recovery_url))
      return
    }
    setProbeModels(result.models)
    if (result.models.length) setTestedConnection(probeConnection)
    const plural = result.count === 1 ? '' : 's'
    setProbeMessage(`Connected — discovered ${result.count} model${plural} from /models.`)
    if (!defaultModel.trim()) {
      const preferred = preferredProbeModel(result.models)
      if (preferred) setDefaultModel(preferred)
    }
  }

  async function handleProbe() {
    setProbeError('')
    setProbeRecoveryUrl(null)
    setProbeMessage('')
    setFormError('')

    const trimmedUrl = baseUrl.trim()
    const needsUrl = !isBranchEnv && requiresBaseUrl
    if (needsUrl && !trimmedUrl) {
      setProbeError('Enter a Base URL before testing this gateway.')
      setInvalidField('base_url')
      return
    }

    const seq = ++probeSeq.current
    const probeConnection = connection
    setTestedConnection(null)
    setProbing(true)
    try {
      const result = await api.probeProvider(
        buildProbeRequest({
          editing,
          dialect,
          credentialSource,
          apiMode,
          baseUrl: trimmedUrl,
          apiKey: apiKey.trim(),
          clearSavedKey,
          isBranchEnv,
        }),
      )
      if (seq === probeSeq.current) applyProbeResult(result, probeConnection)
    } catch (failure) {
      if (seq === probeSeq.current) setProbeError(errorMessage(failure))
    } finally {
      if (seq === probeSeq.current) setProbing(false)
    }
  }

  async function handleSubmit() {
    setFormError('')
    setInvalidField(null)

    const trimmedName = name.trim()
    const trimmedUrl = baseUrl.trim()
    const trimmedKey = apiKey.trim()
    const trimmedModel = defaultModel.trim()

    const validation = validateProviderFields({
      name: trimmedName,
      dialect,
      credentialSource,
      baseUrl: trimmedUrl,
      apiKey: trimmedKey,
      label: preset.label,
      requiresBaseUrl,
      needsNewKey: requiresApiKey && (
        !editing || editing.credential_source === 'branch_env' || (isNeon && !hasSavedKey)
      ),
      encryptionConfigured,
      secureContext,
    })
    if (validation) {
      setFormError(validation.message)
      setInvalidField(validation.field)
      return
    }

    setSubmitting(true)
    try {
      const baseFields = {
        name: trimmedName,
        dialect,
        credential_source: credentialSource,
        api_mode: changedMode,
        base_url: isBranchEnv ? null : trimmedUrl || null,
        default_model: trimmedModel || null,
      }
      const keyPatch = isBranchEnv
        ? {}
        : clearSavedKey
          ? { api_key: null }
          : trimmedKey
            ? { api_key: trimmedKey }
            : {}
      const saved = editing
        ? await api.updateProvider(editing.id, { ...baseFields, ...keyPatch })
        : await api.createProvider({ ...baseFields, api_key: isBranchEnv ? null : trimmedKey || null })
      let refreshError: string | undefined
      if (connection === testedConnection) {
        try {
          await api.refreshProviderModels(saved.id)
        } catch (failure) {
          refreshError = errorMessage(failure)
        }
      }
      setApiKey('')
      onSaved(saved, Boolean(editing), refreshError)
    } catch (failure) {
      setFormError(errorMessage(failure))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <>
      <DialogHeader className="border-b px-4 py-3">
        <DialogTitle>{editing ? `Edit provider — ${editing.name}` : 'Add LLM provider'}</DialogTitle>
      </DialogHeader>

      <ScrollArea
        className="flex min-h-0 flex-1 flex-col"
        viewportClassName="min-h-0 flex-1 !h-auto p-4"
      >
        <form
          id={formId}
          onSubmit={(event) => {
            event.preventDefault()
            event.stopPropagation()
            void handleSubmit()
          }}
          className="flex flex-col gap-3.5 p-0.5"
        >
          <Field data-invalid={invalidField === 'name' || undefined}>
            <FieldLabel htmlFor={`${formId}-name`}>Provider name</FieldLabel>
            <Input
              id={`${formId}-name`}
              value={name}
              onChange={(event) => {
                setName(event.target.value)
                if (invalidField === 'name') setInvalidField(null)
              }}
              placeholder={personal ? 'e.g. My OpenAI key' : 'e.g. OpenAI Prod, Local Ollama, OpenRouter'}
              autoComplete="off"
            />
            <FieldDescription>
              {personal
                ? 'Shown next to its models when you choose one.'
                : 'Unique label shown in the New Run model selector and run provenance reports.'}
            </FieldDescription>
          </Field>

          <Field>
            <FieldLabel htmlFor={`${formId}-dialect`}>Provider preset</FieldLabel>
            <Select
              disabled={probing || submitting}
              value={dialect}
              onValueChange={(value) => handleDialectChange((value || 'openai') as LLMProviderDialect)}
            >
              <SelectTrigger
                id={`${formId}-dialect`}
                aria-label="Provider dialect preset"
                placeholder="Select provider preset"
              />
              <SelectContent>
                {dialects.map((item, idx) => (
                  <SelectItem key={item.dialect} index={idx} value={item.dialect}>
                    {item.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Field>

          {dialect === 'neon_ai_gateway' && (
            <NeonCredentialSourceField
              formId={formId}
              credentialSource={credentialSource}
              disabled={probing || submitting}
              neonAiGatewayConfigured={neonAiGatewayConfigured}
              neonAiGatewayHost={neonAiGatewayHost}
              onChange={handleCredentialSourceChange}
            />
          )}

          {preset.supports_api_mode && (
            <Field>
              <FieldLabel htmlFor={`${formId}-api-mode`}>API dialect</FieldLabel>
              <Select
                disabled={probing || submitting}
                value={apiMode}
                onValueChange={(value) =>
                  setApiMode((value || preset.default_api_mode) as LLMProviderApiMode)
                }
              >
                <SelectTrigger
                  id={`${formId}-api-mode`}
                  aria-label={
                    dialect === 'neon_ai_gateway'
                      ? 'Neon AI Gateway API dialect'
                      : 'OpenAI API dialect'
                  }
                  placeholder="Select API mode"
                />
                <SelectContent>
                  <SelectItem index={0} value="chat">
                    Chat Completions (/chat/completions)
                  </SelectItem>
                  <SelectItem index={1} value="responses">
                    Responses API (/responses)
                  </SelectItem>
                  <SelectItem index={2} value="auto">
                    Auto (DSPy default)
                  </SelectItem>
                </SelectContent>
              </Select>
              <FieldDescription>
                {dialect === 'neon_ai_gateway' ? (
                  <>
                    Auto routes each Neon AI Gateway model to its native endpoint (Anthropic{' '}
                    <code>/anthropic/v1</code>, OpenAI <code>/openai/v1/responses</code>, TypeSafe{' '}
                    <code>/typesafe/v1/systemone</code>, or OpenAI-compatible <code>/v1</code>).
                    Choose Chat Completions or Responses API to force an OpenAI route.
                  </>
                ) : (
                  <>
                    DSPy 3.5 routes OpenAI-compatible gateways via <code>/chat/completions</code>{' '}
                    when set to Chat Completions, or OpenAI&apos;s native <code>/responses</code>{' '}
                    endpoint when set to Responses API.
                  </>
                )}
              </FieldDescription>
            </Field>
          )}

          {!isBranchEnv && (
            <>
              {!personal && <Field data-invalid={invalidField === 'base_url' || undefined}>
                <FieldLabel htmlFor={`${formId}-base-url`}>
                  Base URL{' '}
                  {requiresBaseUrl
                    ? '(required)'
                    : '(optional override)'}
                </FieldLabel>
                <Input
                  id={`${formId}-base-url`}
                  type="url"
                  value={baseUrl}
                  onChange={(event) => {
                    setBaseUrl(event.target.value)
                    if (invalidField === 'base_url') setInvalidField(null)
                  }}
                  placeholder={
                    dialect === 'neon_ai_gateway'
                      ? 'https://<branch-id>-api.ai.<region>.aws.neon.tech'
                      : preset.default_base_url || 'https://gateway.example.com/v1'
                  }
                  autoComplete="off"
                  spellCheck={false}
                />
                <FieldDescription>
                  {(dialect === 'ollama' || dialect === 'vllm') && !allowPrivateEndpoints
                    ? 'Localhost / RFC1918 endpoints require FLEET_ALLOW_PRIVATE_LLM_ENDPOINTS=true on the backend.'
                    : 'SSRF-validated before saving. Cloud metadata IPs and redirects are always blocked.'}
                </FieldDescription>
              </Field>}

              <Field data-invalid={invalidField === 'api_key' || undefined}>
                <FieldLabel htmlFor={`${formId}-api-key`}>
                  {requiresApiKey ? 'API key' : 'API key (optional for local / keyless)'}
                </FieldLabel>
                <InputGroup>
                  <InputGroupInput
                    id={`${formId}-api-key`}
                    type={showKey ? 'text' : 'password'}
                    value={apiKey}
                    disabled={apiKeyDisabled}
                    aria-describedby={`${formId}-api-key-description`}
                    onChange={(event) => {
                      setApiKey(event.target.value)
                      if (invalidField === 'api_key') setInvalidField(null)
                    }}
                    placeholder={
                      hasSavedKey
                        ? `Saved (${editing.api_key_hint ?? 'encrypted'}) — leave blank to keep`
                        : preset.requires_api_key
                          ? 'sk-...'
                          : dialect === 'neon_ai_gateway'
                            ? 'nt_live_...'
                            : 'Leave empty for keyless local endpoint'
                    }
                    autoComplete="new-password"
                    spellCheck={false}
                  />
                  <InputGroupAddon align="inline-end">
                    <Tooltip>
                      <TooltipTrigger
                        render={
                          <InputGroupButton
                            type="button"
                            size="icon-xs"
                            disabled={apiKeyDisabled}
                            aria-label={showKey ? 'Hide API key' : 'Show API key'}
                            onClick={() => setShowKey((prev) => !prev)}
                          />
                        }
                      >
                        {showKey ? (
                          <EyeOff className="size-3.5" aria-hidden="true" />
                        ) : (
                          <Eye className="size-3.5" aria-hidden="true" />
                        )}
                      </TooltipTrigger>
                      <TooltipContent side="top">
                        {showKey ? 'Hide API key' : 'Show API key'}
                      </TooltipContent>
                    </Tooltip>
                  </InputGroupAddon>
                </InputGroup>
                <FieldDescription id={`${formId}-api-key-description`}>
                  {secureContext ? 'Encrypted on the host with Fernet and never returned to the browser.' : insecureKeyMessage}
                </FieldDescription>
              </Field>

              {hasSavedKey && !isNeon && (
                <div className="rounded-lg border px-2 py-1">
                  <Switch
                    size="compact"
                    label="Clear saved API key"
                    checked={clearSavedKey}
                    onToggle={() => {
                      setClearSavedKey((prev) => !prev)
                      setApiKey('')
                    }}
                  />
                </div>
              )}

              {!encryptionConfigured && (requiresApiKey || apiKey.trim().length > 0) && (
                <Alert variant="destructive">
                  <AlertDescription>
                    {personal ? NO_ENCRYPTION : <>
                      Set <code>FLEET_CREDENTIALS_ENCRYPTION_KEY</code> in the backend environment to
                      store encrypted API keys. Keyless local endpoints (Ollama, vLLM) and Neon AI
                      Gateway branch-env providers work without it.
                    </>}
                  </AlertDescription>
                </Alert>
              )}
            </>
          )}

          {/* Live probe & model discovery */}
          <div className="flex flex-col gap-2.5 rounded-lg border bg-muted/20 p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0">
                <p
                  className={`${typeClass('body')} weight-semibold text-foreground`}
                >
                  Connection &amp; model discovery
                </p>
                <p className={`${typeClass('caption')} text-muted-foreground`}>
                  Verify credentials and populate models directly from <code>/models</code>.
                </p>
              </div>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={probing || submitting}
                onClick={() => void handleProbe()}
                data-testid="probe-provider-button"
              >
                <PlugZap className="size-3.5" aria-hidden="true" />
                {probing ? 'Testing…' : 'Test & Fetch /models'}
              </Button>
            </div>

            {probeMessage && (
              <div
                role="status"
                className="flex flex-col gap-1.5 rounded-md border border-border/80 bg-card p-2.5"
              >
                <div className={`${typeClass('caption')} flex items-center gap-1.5 text-foreground`}>
                  <CheckCircle2 className="size-3.5 shrink-0 text-success" aria-hidden="true" />
                  <span>{probeMessage}</span>
                </div>
                {probeModels.length > 0 && (
                  <div className="flex flex-wrap gap-1">
                    {probeModels.slice(0, 6).map((item) => (
                      <Badge key={item.id} variant="secondary" className="font-mono text-[11px]">
                        {item.id}
                      </Badge>
                    ))}
                    {probeModels.length > 6 && (
                      <Badge variant="outline" className="text-[11px]">
                        +{probeModels.length - 6} more
                      </Badge>
                    )}
                  </div>
                )}
              </div>
            )}

            {probeError && (
              <Alert variant="destructive">
                <AlertDescription className="flex flex-col gap-1">
                  <span>{probeError}</span>
                  {probeRecoveryUrl && (
                    <a
                      href={probeRecoveryUrl}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="w-fit rounded-sm underline underline-offset-2 outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
                    >
                      Open Neon AI Gateway billing recovery{' '}
                      <span className="sr-only">(opens in a new tab)</span>
                    </a>
                  )}
                </AlertDescription>
              </Alert>
            )}

            <Field>
              <FieldLabel htmlFor={`${formId}-default-model`}>Default model (optional)</FieldLabel>
              <ModelCombobox
                id={`${formId}-default-model`}
                ariaLabel="Default provider model"
                value={defaultModel}
                onChange={setDefaultModel}
                models={probeModels}
                loading={probing}
                onRefresh={() => void handleProbe()}
                placeholder="Select a fetched model or type any model ID…"
                emptyHint="Click 'Test & Fetch /models' or type a custom model ID."
              />
            </Field>
          </div>

          {formError && (
            <Alert variant="destructive">
              <AlertDescription>{formError}</AlertDescription>
            </Alert>
          )}
        </form>
      </ScrollArea>

      <DialogFooter className="mx-0 mb-0 border-t px-4 py-3">
        <Button type="button" variant="outline" disabled={submitting} onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" form={formId} disabled={submitting} data-testid="save-provider-button">
          {submitting ? 'Saving…' : editing ? 'Save provider' : 'Add provider'}
        </Button>
      </DialogFooter>
    </>
  )
}

const PROVIDER_LIST = '@container min-w-0 divide-y divide-border/60'
const PROVIDER_ROW =
  'flex min-w-0 flex-col gap-3 py-4 @lg:flex-row @lg:items-center @lg:justify-between'

function SectionHeader({ personal, allowPrivateEndpoints, canAdd, onAdd }: {
  personal: boolean
  allowPrivateEndpoints: boolean
  canAdd: boolean
  onAdd: (event: React.MouseEvent<HTMLButtonElement>) => void
}) {
  return (
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div className="flex min-w-0 flex-col gap-1">
        <h2 className={`${typeClass('title')} weight-semibold`}>
          {personal ? 'Your model providers' : 'LLM Providers'}
        </h2>
        <p className={`${typeClass('body')} text-muted-foreground`}>
          {personal
            ? 'Your threads use these keys. Only you can use them, and Fleet never shows them again.'
            : <>Register API endpoints and fetch live <code>/models</code> catalogs for chat and optimization.</>}
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {!personal && (
          <Badge variant={allowPrivateEndpoints ? 'secondary' : 'outline'}>
            {allowPrivateEndpoints ? 'Private/local endpoints allowed' : 'Public HTTPS endpoints only'}
          </Badge>
        )}
        <Button
          type="button"
          size="sm"
          disabled={!canAdd}
          onClick={onAdd}
          data-testid="add-provider-button"
        >
          <Plus className="size-3.5" aria-hidden="true" />
          Add provider
        </Button>
      </div>
    </div>
  )
}

function NoProviders({ personal, canAdd, onAdd }: {
  personal: boolean
  canAdd: boolean
  onAdd: (event: React.MouseEvent<HTMLButtonElement>) => void
}) {
  return (
    <div className="flex flex-col items-start gap-3 py-4">
      <div className="flex items-center gap-2">
        <KeyRound className="size-4 text-muted-foreground" aria-hidden="true" />
        <h3 className={`${typeClass('subtitle')} weight-semibold`}>
          {personal ? 'No model provider yet' : 'No custom LLM providers registered yet'}
        </h3>
      </div>
      <p className={`${typeClass('body')} max-w-2xl text-muted-foreground`}>
        {personal ? 'Add one to start chatting, then choose its model in Models.' : <>
          Runs currently fall back to your workspace <code>.env</code> models. Add Neon AI
          Gateway (branch env or explicit), OpenAI, Anthropic, Gemini, OpenRouter, TypeSafe
          (Jev), or a local Ollama/vLLM endpoint to use their models in chat and optimization.
        </>}
      </p>
      <Button type="button" size="sm" disabled={!canAdd} onClick={onAdd}>
        <Plus className="size-3.5" aria-hidden="true" />
        Add first provider
      </Button>
    </div>
  )
}

/** Says that keys cannot be saved yet, and tells an administrator how to fix it. */
function EncryptionNotice({ personal }: { personal: boolean }) {
  if (personal) return <Alert role="status"><AlertDescription>{NO_ENCRYPTION}</AlertDescription></Alert>
  return (
    <div
      className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4"
      role="region"
      aria-label="Provider credential encryption status"
      data-testid="encryption-warning-banner"
    >
      <div className="flex items-start gap-2.5">
        <ShieldAlert className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
        <div className="flex min-w-0 flex-col gap-1">
          <p
            className={`${typeClass('subtitle')} [overflow-wrap:anywhere] weight-semibold text-foreground`}
          >
            FLEET_CREDENTIALS_ENCRYPTION_KEY is not configured
          </p>
          <p className={`${typeClass('body')} text-muted-foreground`}>
            Providers that require API keys cannot save credentials until a host encryption key
            is added to your backend <code>.env</code>. Keyless local endpoints (Ollama, vLLM)
            and Neon AI Gateway branch-env providers still work without it.
          </p>
        </div>
      </div>
      <CodeBlock size="sm">
        <CodeBlockHeader>
          <CodeBlockTitle>Generate a Fernet encryption key (run in backend/)</CodeBlockTitle>
          <CodeBlockActions>
            <Tooltip>
              <TooltipTrigger render={<span className="inline-flex" />}>
                <CodeBlockCopyButton
                  value={FERNET_KEY_SNIPPET}
                  aria-label="Copy Fernet key command"
                />
              </TooltipTrigger>
              <TooltipContent side="top">Copy key generator command</TooltipContent>
            </Tooltip>
          </CodeBlockActions>
        </CodeBlockHeader>
        <CodeBlockContent wrap>{FERNET_KEY_SNIPPET}</CodeBlockContent>
      </CodeBlock>
    </div>
  )
}

export function ProvidersSection({
  personal = false,
  dialects,
  loadError,
  onRetry,
  api,
  providers,
  encryptionConfigured,
  allowPrivateEndpoints,
  neonAiGatewayConfigured = false,
  neonAiGatewayHost = null,
  loading,
  onChanged,
  onOpenModels,
}: {
  /** The providers belong to one user instead of the workspace. */
  personal?: boolean
  api: FleetApi
  loadError: string | null
  onRetry: () => void
  dialects: ProviderDialectView[]
  providers: LLMProviderView[] | null
  encryptionConfigured: boolean
  allowPrivateEndpoints: boolean
  neonAiGatewayConfigured?: boolean
  neonAiGatewayHost?: string | null
  loading: boolean
  onOpenModels: () => void
  onChanged: (announcement?: string) => Promise<void> | void
}) {
  const editorTrigger = useRef<HTMLButtonElement | null>(null)
  const nextEditorId = useRef(0)
  const [editor, setEditor] = useState<{ id: number; provider: LLMProviderView | null } | null>(null)

  const [refreshingId, setRefreshingId] = useState<string | null>(null)
  const [cardNotice, setCardNotice] = useState<Record<string, { ok: boolean; text: string }>>({})

  const [deleteTarget, setDeleteTarget] = useState<LLMProviderView | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState('')

  function openEditor(event: React.MouseEvent<HTMLButtonElement>, provider: LLMProviderView | null) {
    editorTrigger.current = event.currentTarget
    setEditor({ id: ++nextEditorId.current, provider })
  }

  async function handleRefreshModels(provider: LLMProviderView) {
    setRefreshingId(provider.id)
    setCardNotice((prev) => {
      const next = { ...prev }
      delete next[provider.id]
      return next
    })
    try {
      const result = await api.refreshProviderModels(provider.id)
      setCardNotice((prev) => ({
        ...prev,
        [provider.id]: {
          ok: true,
          text: `Refreshed ${result.count} model${result.count === 1 ? '' : 's'} from /models.`,
        },
      }))
      await onChanged(`Refreshed ${result.count} models for ${provider.name}.`)
    } catch (failure) {
      setCardNotice((prev) => ({
        ...prev,
        [provider.id]: { ok: false, text: errorMessage(failure) },
      }))
    } finally {
      setRefreshingId(null)
    }
  }

  return (
    <div className="flex flex-col gap-5" data-testid="providers-section">
      <SectionHeader
        personal={personal} allowPrivateEndpoints={allowPrivateEndpoints}
        canAdd={dialects.length > 0} onAdd={(event) => openEditor(event, null)}
      />

      {!encryptionConfigured && (!personal || providers) && <EncryptionNotice personal={personal} />}

      {loadError !== null ? (
        <Alert variant="destructive">
          <AlertDescription>Unable to load providers. {loadError}</AlertDescription>
          <Button size="sm" variant="outline" onClick={onRetry}>Retry</Button>
        </Alert>
      ) : loading && !providers ? (
        <div className={PROVIDER_LIST} role="status" aria-label="Loading providers">
          {[0, 1, 2].map((idx) => (
            <div
              key={idx}
              className={PROVIDER_ROW}
            >
              <div className="grid min-w-0 flex-1 gap-2">
                <Skeleton className="h-5 w-36 bg-hover motion-reduce:animate-none" />
                <Skeleton className="h-4 w-full max-w-64 bg-hover motion-reduce:animate-none" />
              </div>
              <Skeleton className="h-7 w-40 bg-hover motion-reduce:animate-none" />
            </div>
          ))}
        </div>
      ) : !providers || providers.length === 0 ? (
        <NoProviders personal={personal} canAdd={dialects.length > 0} onAdd={(event) => openEditor(event, null)} />
      ) : (
        <div className={PROVIDER_LIST} role="region" aria-label="Registered LLM providers">
          {providers.map((provider) => {
            const preset = dialects.find(item => item.dialect === provider.dialect)
            const isRefreshing = refreshingId === provider.id
            const notice = cardNotice[provider.id]
            const showModeBadge = preset
              ? Boolean(preset.supports_api_mode)
              : (
                  provider.dialect === 'openai'
                  || provider.dialect === 'openai_compatible'
                  || provider.dialect === 'neon_ai_gateway'
                )

            return (
              <div
                key={provider.id}
                data-testid={`provider-row-${provider.id}`}
                className={PROVIDER_ROW}
              >
                <div className="flex min-w-0 flex-col gap-3">
                  <div className="flex min-w-0 flex-col items-start gap-2">
                    <div className="min-w-0">
                      <h3
                        className={`${typeClass('subtitle')} weight-semibold [overflow-wrap:anywhere] text-foreground`}
                        title={provider.name}
                      >
                        {provider.name}
                      </h3>
                      <p className={`${typeClass('caption')} mt-0.5 [overflow-wrap:anywhere] font-mono text-muted-foreground`}>
                        {provider.credential_source === 'branch_env'
                          ? (neonAiGatewayHost ?? 'Branch env (NEON_AI_GATEWAY_BASE_URL)')
                          : (provider.base_url || preset?.default_base_url || 'Provider default endpoint')}
                      </p>
                    </div>
                    <div className="flex max-w-full flex-wrap gap-1">
                      <Badge variant="secondary">{preset?.label ?? provider.dialect}</Badge>
                      {provider.credential_source === 'branch_env' && (
                        <Badge variant="outline">Branch env</Badge>
                      )}
                      {showModeBadge && (
                        <Badge variant="outline">{API_MODE_LABEL[provider.api_mode]}</Badge>
                      )}
                    </div>
                  </div>

                  <dl className="flex flex-wrap gap-x-4 gap-y-2">
                    <div className="min-w-0">
                      <dt className={`${typeClass('caption')} text-muted-foreground`}>API key</dt>
                      <dd className={`${typeClass('body')} [overflow-wrap:anywhere] font-mono text-foreground`}>
                        {provider.credential_source === 'branch_env'
                          ? 'NEON_AI_GATEWAY_TOKEN'
                          : provider.has_api_key
                            ? (provider.api_key_hint ?? 'Saved')
                            : 'No API key'}
                      </dd>
                    </div>
                    <div className="min-w-0">
                      <dt className={`${typeClass('caption')} text-muted-foreground`}>Default model</dt>
                      <dd
                        className={`${typeClass('body')} [overflow-wrap:anywhere] font-mono text-foreground`}
                        title={provider.default_model ?? undefined}
                      >
                        {provider.default_model || '—'}
                      </dd>
                    </div>
                  </dl>

                  <div className="flex min-w-0 flex-col gap-1.5">
                    <p className={`${typeClass('caption')} tabular-nums text-muted-foreground`}>
                      {provider.cached_models.length} cached model
                      {provider.cached_models.length === 1 ? '' : 's'} ·{' '}
                      {formatTimestamp(provider.last_tested_at, 'Never tested')}
                    </p>
                    {notice && (
                      <p
                        role={notice.ok ? 'status' : 'alert'}
                        className={`${typeClass('caption')} [overflow-wrap:anywhere] ${notice.ok ? 'text-foreground' : 'text-destructive'}`}
                      >
                        {notice.text}
                      </p>
                    )}
                  </div>
                </div>
                <div className="flex shrink-0 flex-wrap items-center gap-2 @lg:justify-end">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={isRefreshing}
                    onClick={() => void handleRefreshModels(provider)}
                    data-testid={`refresh-provider-${provider.id}`}
                  >
                    <RefreshCw
                      className={`size-3.5 ${isRefreshing ? 'animate-spin motion-reduce:animate-none' : ''}`}
                      aria-hidden="true"
                    />
                    {isRefreshing ? 'Fetching…' : 'Fetch /models'}
                  </Button>

                  <div className="flex flex-wrap items-center gap-1">
                    {(provider.default_model || provider.cached_models.length > 0) && (
                      <Button type="button" variant="ghost" size="sm" onClick={onOpenModels}>
                        Open Models
                      </Button>
                    )}
                    <Tooltip>
                      <TooltipTrigger
                        render={
                          <Button
                            type="button"
                            size="icon-sm"
                            variant="ghost"
                            aria-label={`Edit provider ${provider.name}`}
                            disabled={!preset}
                            onClick={(event) => openEditor(event, provider)}
                            data-testid={`edit-provider-${provider.id}`}
                          />
                        }
                      >
                        <Pencil className="size-3.5" aria-hidden="true" />
                      </TooltipTrigger>
                      <TooltipContent side="top">Edit provider</TooltipContent>
                    </Tooltip>

                    <Tooltip>
                      <TooltipTrigger
                        render={
                          <Button
                            type="button"
                            size="icon-sm"
                            variant="ghost"
                            aria-label={`Delete provider ${provider.name}`}
                            onClick={() => {
                              setDeleteError('')
                              setDeleteTarget(provider)
                            }}
                            data-testid={`delete-provider-${provider.id}`}
                          />
                        }
                      >
                        <Trash2 className="size-3.5" aria-hidden="true" />
                      </TooltipTrigger>
                      <TooltipContent side="top">Delete provider</TooltipContent>
                    </Tooltip>
                  </div>
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* Add / Edit Provider Dialog (remounted per open session) */}
      <Dialog open={editor !== null} onOpenChange={open => { if (!open) setEditor(null) }}>
        <DialogContent finalFocus={editorTrigger} className="flex max-h-[min(760px,calc(100dvh-4rem))] flex-col gap-0 p-0 sm:max-w-lg">
          {editor && (
            <ProviderFormBody
              personal={personal}
              dialects={dialects}
              key={editor.id}
              api={api}
              editing={editor.provider}
              encryptionConfigured={encryptionConfigured}
              allowPrivateEndpoints={allowPrivateEndpoints}
              neonAiGatewayConfigured={neonAiGatewayConfigured}
              neonAiGatewayHost={neonAiGatewayHost}
              onCancel={() => setEditor(null)}
              onSaved={(saved, isEdit, refreshError) => {
                if (refreshError) {
                  setCardNotice(current => ({
                    ...current, [saved.id]: { ok: false, text: `Provider saved. Could not fetch models. ${refreshError}` },
                  }))
                }
                setEditor(current => current?.id === editor.id ? null : current)
                void onChanged(
                  isEdit ? `Updated provider ${saved.name}.` : `Added provider ${saved.name}.`,
                )
              }}
            />
          )}
        </DialogContent>
      </Dialog>

      {/* Delete Provider AlertDialog with in-modal 409 error display */}
      <AlertDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => {
          if (!open && !deleting) {
            setDeleteTarget(null)
            setDeleteError('')
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete LLM provider?</AlertDialogTitle>
            <AlertDialogDescription>
              {deleteTarget?.credential_source === 'branch_env' ? (
                <>
                  Permanently removes <code>{deleteTarget.name}</code> from your registered
                  providers. Branch environment variables in <code>.env</code> are left untouched.
                </>
              ) : (
                <>
                  Permanently removes <code>{deleteTarget?.name}</code> and its encrypted
                  credentials.
                </>
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>

          {deleteError && (
            <Alert variant="destructive">
              <AlertDescription>{deleteError}</AlertDescription>
            </Alert>
          )}

          <AlertDialogFooter>
            {/workspace defaults|default models/.test(deleteError) && (
              <Button type="button" variant="outline" disabled={deleting} onClick={() => {
                setDeleteTarget(null)
                onOpenModels()
              }}>Open Models</Button>
            )}
            <AlertDialogCancel disabled={deleting}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={deleting}
              onClick={async () => {
                if (!deleteTarget) return
                setDeleteError('')
                setDeleting(true)
                try {
                  const targetName = deleteTarget.name
                  await api.deleteProvider(deleteTarget.id)
                  setDeleteTarget(null)
                  await onChanged(`Deleted provider ${targetName}.`)
                } catch (failure) {
                  setDeleteError(errorMessage(failure))
                } finally {
                  setDeleting(false)
                }
              }}
            >
              {deleting ? 'Deleting…' : 'Delete provider'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
