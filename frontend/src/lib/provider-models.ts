import type { LLMProviderView } from '@/lib/api'

const DIRECT_JEV_MODEL_RE = /^(?:typesafe[:/])?jev(?:-[^\s/]+)?$/i
export const NEON_JEV_MODEL_RE =
  /^(?:typesafe[:/])?(?:typesafe-ai\/jev(?:-[^\s/]+)?|typesafeai-jev(?:-[^\s/]+)?|openjev(?:-[^\s/]+)?|jev(?:-[^\s/]+)?)$/i

function isDecisionModelForDialect(
  dialect: LLMProviderView['dialect'],
  name: string,
): boolean {
  const trimmed = name.trim()
  if (dialect === 'typesafe') return DIRECT_JEV_MODEL_RE.test(trimmed)
  return NEON_JEV_MODEL_RE.test(trimmed)
}

/** Adds the models of a provider that fit a decision role or a chat role, by their saved name. */
export function addProviderRoleOptions(
  options: Map<string, string>,
  provider: LLMProviderView,
  decision: boolean,
) {
  const allowsDecision = provider.dialect === 'typesafe' || provider.dialect === 'neon_ai_gateway'
  if (decision && !allowsDecision) return
  if (!decision && provider.dialect === 'typesafe') return
  const roleByModel = new Map(provider.cached_models.map(item => [item.id, item.role]))
  if (provider.default_model && !roleByModel.has(provider.default_model)) {
    roleByModel.set(provider.default_model, undefined)
  }
  for (const [name, modelRole] of roleByModel) {
    const matchesJev = isDecisionModelForDialect(provider.dialect, name)
    const isDecisionCandidate =
      provider.dialect === 'typesafe'
        ? matchesJev
        : provider.dialect === 'neon_ai_gateway'
          ? modelRole === 'decision' || matchesJev
          : modelRole === 'decision'
    if (decision !== isDecisionCandidate) continue
    options.set(`provider/${provider.id}/${name}`, `${provider.name} · ${name}`)
  }
}
