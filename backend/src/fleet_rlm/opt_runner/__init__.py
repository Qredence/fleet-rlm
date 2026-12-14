"""Optimization job admission, host caches and worker supervision."""

from .admission import SKILL_REVISION_BENCHMARK, admit_optimization_job
from .artifacts import (
    ActiveArtifacts,
    OverviewData,
    OverviewTargetData,
    fallback_rlm_incumbent,
    load_overview_data,
    resolve_active_artifacts,
    validate_artifact_before_promote,
)
from .cache import (
    builtin_dataset_path,
    delete_dataset_from_backend,
    ensure_private_cache_dir,
    evict_cached_dataset,
    materialize_artifact,
    materialize_dataset_bytes,
    store_dataset_bytes,
)
from .common import (
    DatasetStorageBackend,
    JobAdmissionError,
    JobRunSpec,
    OptimizationBranchMode,
    OptimizationRuntimeLike,
    ResolvedRoleCredential,
    coerce_target,
    env_path_for_target,
    memory_workflow,
    mlflow_run_url,
    optimization_experiment,
    resolve_eval_datasets_dir,
    resolve_skills_dir,
)
from .neon import NEON_API_BASE, create_ephemeral_neon_branch, delete_ephemeral_neon_branch
from .supervisor import (
    CANCEL_SIGKILL_GRACE_SECONDS,
    MEMORY_EVALUATION_POOL_SIZE,
    OPT_LOG_MAX_BYTES,
    append_log_tail,
    build_subprocess_env,
    read_latest_progress,
    shutdown_optimization_runtime,
    supervise_optimization_job,
)
