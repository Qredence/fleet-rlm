import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { MemoryEvaluationReport as EvaluationReport } from '@/lib/api'
import { MemoryEvaluationReport } from './MemoryEvaluationReport'

const report: EvaluationReport = {
  benchmark: 'web-truncation-v1',
  versions: { baseline: '', current: 'Tested procedure' },
  results: { current: { verdict: 'Worse', qualified: false, recall_passed: false } },
  recall: { current: {
    relevant: { supplied: true, preserved: true },
    readable: { supplied: true, preserved: true },
  } },
  search_cases: 42,
  holdout_cases: 4,
  offer_proposal: false,
  rows: [
    { case: 'relevant', repeat: 1, arm: 'baseline', applicable: true, correct: true, supported: true, provider_requests: 4 },
    { case: 'relevant', repeat: 1, arm: 'current', applicable: true, correct: false, supported: true, provider_requests: 3 },
    { case: 'readable', repeat: 1, arm: 'baseline', applicable: false, correct: true, supported: true, provider_requests: 1 },
    { case: 'readable', repeat: 1, arm: 'current', applicable: false, correct: true, supported: true, provider_requests: 1 },
  ],
}

describe('memory evaluation report', () => {
  it('shows paired findings before the raw evidence disclosure', () => {
    const html = renderToStaticMarkup(<MemoryEvaluationReport report={report} testedArm="current" />)
    const insights = html.split('<details')[0]
    expect(insights).toContain('Evaluation insights')
    expect(insights).toContain('2/2 → 1/2')
    expect(insights).toContain('5 → 4')
    expect(insights).toContain('Relevant (run 1)')
    expect(insights).toContain('The source check still passed.')
    expect(insights).toContain('1/1 controls')
    expect(insights).toContain('Readable')
    expect(insights).toContain('GEPA kept the original wording after validation.')
    expect(html).toContain('aria-label="Filter by case"')
    expect(html).toContain('aria-label="Next page"')
  })

  it('keeps stale evidence out of the current memory insights', () => {
    const html = renderToStaticMarkup(<MemoryEvaluationReport report={report} />)
    expect(html).not.toContain('Evaluation insights')
    expect(html).toContain('Evaluation evidence')
  })
})
