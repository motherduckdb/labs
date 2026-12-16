#!/usr/bin/env python3
"""Run the checkpointed 35-day live-agent action-surface acceptance."""

from agentic_company.action_surface_acceptance import (
    COMPLETION_ARTIFACT_NAMES,
    DURABLE_ARTIFACT_NAMES,
    FINGERPRINT_TABLES,
    _acceptance_window_failures,
    _append_completion_report,
    _bounded_checkpoint_replay,
    _classify_acceptance_findings,
    _export_internal_model_retries,
    _invalidate_incomplete_outputs,
    _load_run_ledger,
    _mark_runtime_segment_halted,
    _prepare_manifest,
    _record_runtime_segment,
    _reset_fresh_artifacts,
    _run_main_erp_audit,
    _runtime_model_policy_failures,
    _validate_isolated_database,
    _validate_resume_state_date,
    _write_determinism_evidence,
    _write_run_ledger,
    main,
    run_tick,
    supplier_quote_integrity,
)


if __name__ == "__main__":
    raise SystemExit(main())
