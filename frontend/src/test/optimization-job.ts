import type { OptimizationJobDetail } from '@/lib/api'

/** A completed Memory Gate run that qualifies for promotion. */
export function optimizationJob(changes: Partial<OptimizationJobDetail> = {}): OptimizationJobDetail {
  return {
    id: 'job-1',
    target: 'memory',
    status: 'completed',
    stage: 'completed',
    dataset_source: 'builtin',
    dataset_name: 'memory.jsonl',
    dataset_id: null,
    config_json: {},
    progress_json: {},
    saved: true,
    baseline_score: 0.77,
    optimized_score: 0.83,
    train_size: 70,
    val_size: 0,
    holdout_size: 30,
    artifact_object_key: 'optimizations/artifacts/job-1/memory.json',
    artifact_sha256: '0123456789abcdef'.repeat(4),
    artifact_size_bytes: 1024,
    resolved_decision_model: 'typesafe:jev-1.14.0',
    decision_provider_id: 'prov-typesafe',
    mlflow_run_id: null,
    mlflow_experiment: null,
    mlflow_run_url: null,
    cancel_requested: false,
    error: null,
    created_at: '2026-11-26T00:00:00Z',
    started_at: '2026-11-26T00:00:01Z',
    finished_at: '2026-11-26T00:01:00Z',
    report_json: { eligible: true },
    log_tail: '',
    promotion_blocked_reason: null,
    ...changes,
  }
}
