import type { ReasoningEffort } from './api'

export const effortLabels: Record<ReasoningEffort, string> = {
  none: 'None', minimal: 'Minimal', low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max',
}

/** A model's own name, without the provider that serves it. */
export const modelName = (id: string) => id.replace(/^provider\/[^/]+\//, '').replace(/^openai\//, '').replace(/^gpt-/i, 'GPT-')
