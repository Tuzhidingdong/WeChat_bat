"""Unified Worker Dispatch, State Machine, and Recovery/Reconciliation Engine.

Provides general-purpose lifecycle management for OpenCode CLI Workers across
all accounts, articles, chunks, and models without chunk-specific hardcoding.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any


# Canonical Dispatch / Submission Stages
STAGE_PREPARED = "PREPARED"
STAGE_SUBMITTING = "SUBMITTING"
STAGE_SUBMITTED = "SUBMITTED"
STAGE_REJECTED_BEFORE_SUBMISSION = "REJECTED_BEFORE_SUBMISSION"
STAGE_COMPLETED = "COMPLETED"
STAGE_FAILED = "FAILED"
STAGE_UNKNOWN = "UNKNOWN"

# Canonical Reconciliation Actions
ACTION_RESUME_JOB = "RESUME_JOB"
ACTION_RETRY_NEW_ATTEMPT = "RETRY_NEW_ATTEMPT"
ACTION_BLOCK_UNKNOWN = "BLOCK_UNKNOWN"

_PRE_SUBMISSION_ERROR_MARKERS = (
    "blocked by the Dispatch free-model whitelist",
    "not in the authorized",
    "OpenCode CLI was not found on PATH",
    "Required restricted Worker Agent is missing",
    "PRE_SUBMISSION_REJECTED",
    "MODEL_NOT_AUTHORIZED_PRE_SUBMISSION",
)


def new_attempt_id() -> str:
    """Generate a unique per-attempt identifier."""
    return f"att-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class ReconciliationDecision:
    action: str  # ACTION_RESUME_JOB | ACTION_RETRY_NEW_ATTEMPT | ACTION_BLOCK_UNKNOWN
    reason: str
    job_id: str | None = None
    reconciled_state: str | None = None
    submission_stage: str = STAGE_UNKNOWN
    evidence: str = ""


def is_proven_pre_submission_error(error_text: str | None) -> bool:
    """Return True if error_text is a known pre-submission rejection marker."""
    if not error_text:
        return False
    lowered = error_text.casefold()
    return any(marker.casefold() in lowered for marker in _PRE_SUBMISSION_ERROR_MARKERS)


def _scan_local_cli_jobs_with_status(
    project_root: Path,
    *,
    worker_slot: str | None = None,
    input_signature: str | None = None,
    model_id: str | None = None,
    role: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Scan Job records; slot-wide callers omit model/input filters."""
    cli_jobs_dir = project_root / "data" / "runtime" / "opencode" / "cli_jobs"
    if not cli_jobs_dir.is_dir():
        return [], False
    try:
        record_paths = sorted(cli_jobs_dir.glob("*/job.json"))
    except OSError:
        return [], False
    matches: list[dict[str, Any]] = []
    scan_ok = True
    for record_path in record_paths:
        try:
            data = json.loads(record_path.read_text(encoding="utf-8", errors="strict"))
        except Exception:
            scan_ok = False
            continue
        if not isinstance(data, dict):
            scan_ok = False
            continue
        if (
            not str(data.get("job_id") or "")
            or str(data.get("job_id")) != record_path.parent.name
            or not str(data.get("role") or "").strip()
            or not str(data.get("worker_slot") or "").strip()
        ):
            scan_ok = False
            continue
        if worker_slot and data.get("worker_slot") != worker_slot:
            continue
        if role and data.get("role") != role:
            continue
        if input_signature and data.get("input_signature") != input_signature:
            continue
        if model_id and data.get("model_id") != model_id:
            continue
        matches.append(data)
    return matches, scan_ok

def _scan_local_cli_jobs(
    project_root: Path,
    *,
    worker_slot: str | None = None,
    input_signature: str | None = None,
    model_id: str | None = None,
) -> list[dict[str, Any]]:
    """Scan local OpenCode CLI job records matching the given filters."""
    matches, _ = _scan_local_cli_jobs_with_status(
        project_root,
        worker_slot=worker_slot,
        input_signature=input_signature,
        model_id=model_id,
    )
    return matches


def _scan_diagnostics_pre_submission(
    diagnostics_dir: Path | None,
    *,
    model_id: str | None = None,
) -> tuple[bool, str]:
    """Check if local diagnostics prove all recorded attempts failed before submission."""
    if diagnostics_dir is None or not diagnostics_dir.is_dir():
        return False, ""
    attempt_files = sorted(diagnostics_dir.glob("attempt_*.json"))
    if not attempt_files:
        return False, ""
    saw_pre_submission = False
    for path in attempt_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if model_id and data.get("model_id") and data.get("model_id") != model_id:
            continue
        if data.get("job_id"):
            # A job_id was created in diagnostics; cannot treat as pure pre-submission.
            return False, ""
        err = str(data.get("remote_error") or data.get("error") or "")
        if data.get("submission_stage") == STAGE_REJECTED_BEFORE_SUBMISSION or is_proven_pre_submission_error(err):
            saw_pre_submission = True
        else:
            return False, ""
    if saw_pre_submission:
        return True, f"diagnostics_pre_submission_verified ({len(attempt_files)} attempt(s))"
    return False, ""


def _intent_matches_cli_job(
    intent: dict[str, Any],
    job: dict[str, Any],
    *,
    model_id: str | None,
    input_signature: str | None,
) -> bool:
    if intent.get("job_id") and str(intent.get("job_id")) != str(job.get("job_id") or ""):
        return False
    if intent.get("role") and intent.get("role") != job.get("role"):
        return False
    if model_id and model_id != job.get("model_id"):
        return False
    if input_signature and input_signature != job.get("input_signature"):
        return False
    if intent.get("task_sha256") and intent.get("task_sha256") != job.get("task_sha256"):
        return False
    if intent.get("agent_policy_sha256") and intent.get("agent_policy_sha256") != job.get("agent_policy_sha256"):
        return False
    for key in ("artifact_path", "result_path"):
        if intent.get(key):
            left = str(Path(str(intent[key])).expanduser().resolve()).casefold()
            right = str(Path(str(job.get(key) or "")).expanduser().resolve()).casefold()
            if left != right:
                return False
    return bool(intent.get("job_id") or model_id or input_signature)


def _cli_job_output_conflicts_intent(intent: dict[str, Any], job: dict[str, Any]) -> bool:
    from scripts.opencode_cli_runner import _job_output_paths_conflict
    return _job_output_paths_conflict(
        job,
        expected_artifact=intent.get("artifact_path"),
        expected_result=intent.get("result_path"),
    )


def reconcile_chunk_intent(
    *,
    record: dict[str, Any],
    project_root: str | Path,
    worker_slot: str,
    diagnostics_dir: Path | None = None,
    client: Any = None,
) -> ReconciliationDecision:
    """Reconcile intent only after slot-wide historical Job lifecycle inspection."""
    root = Path(project_root)
    job_id = record.get("job_id")
    model_id = record.get("model_id")
    input_sig = record.get("attempt_input_sha") or record.get("input_sha256") or record.get("input_signature")
    err_msg = str(record.get("remote_error") or record.get("last_exception") or "")

    # First discover every Job in this physical slot without filtering by model,
    # input signature, task SHA or Agent policy. Identity is compared only after
    # each candidate has been observed and classified.
    cli_jobs_dir = root / "data" / "runtime" / "opencode" / "cli_jobs"
    if cli_jobs_dir.is_dir():
        slot_jobs, slot_scan_ok = _scan_local_cli_jobs_with_status(
            root,
            worker_slot=worker_slot,
            role=record.get("role"),
        )
        if not slot_scan_ok:
            return ReconciliationDecision(
                action=ACTION_BLOCK_UNKNOWN,
                reason="SLOT_WIDE_JOB_SCAN_INCOMPLETE",
                job_id=str(job_id) if job_id else None,
                submission_stage=STAGE_UNKNOWN,
                evidence="one or more local Job records could not be read; slot ownership cannot be established",
            )

        from scripts.opencode_cli_runner import (
            inspect_cli_job_lifecycle,
            mark_cli_job_interrupted,
            persist_observed_job_result,
            recover_cli_job_session_export,
        )
        observations: list[dict[str, Any]] = []
        for local_job in slot_jobs:
            candidate_id = str(local_job.get("job_id") or "")
            if not candidate_id:
                return ReconciliationDecision(
                    action=ACTION_BLOCK_UNKNOWN,
                    reason="SLOT_JOB_ID_MISSING",
                    submission_stage=STAGE_UNKNOWN,
                    evidence="a same-slot Job record has no job_id; it cannot be safely reconciled",
                )
            observation = inspect_cli_job_lifecycle(root, candidate_id)
            if observation.get("state") == "PROCESS_IDENTITY_UNKNOWN":
                return ReconciliationDecision(
                    action=ACTION_BLOCK_UNKNOWN,
                    reason="SLOT_JOB_PROCESS_IDENTITY_UNKNOWN",
                    job_id=candidate_id,
                    reconciled_state=str(local_job.get("state") or "outcome_unknown"),
                    submission_stage=STAGE_UNKNOWN,
                    evidence=str(observation.get("reason") or "process/sidecar identity is unknown")[:500],
                )
            observations.append(observation)

        active_jobs = [item for item in observations if item.get("state") == "ACTIVE_VERIFIED"]
        if len(active_jobs) > 1:
            pid_owners: dict[int, list[str]] = {}
            for item in active_jobs:
                for active_pid in item.get("active_pids", []):
                    pid_owners.setdefault(int(active_pid), []).append(str(item.get("job_id")))
            duplicate_pids = {
                pid: owners for pid, owners in pid_owners.items() if len(owners) > 1
            }
            if duplicate_pids:
                details = "; ".join(
                    f"PID {pid} claimed by Jobs {', '.join(owners)}"
                    for pid, owners in sorted(duplicate_pids.items())
                )
                return ReconciliationDecision(
                    action=ACTION_BLOCK_UNKNOWN,
                    reason="SLOT_PROCESS_PID_CLAIMED_BY_MULTIPLE_JOBS",
                    job_id=str(job_id) if job_id else None,
                    reconciled_state="outcome_unknown",
                    submission_stage=STAGE_UNKNOWN,
                    evidence=details[:700],
                )
            details = "; ".join(
                f"{item.get('job_id')} pids={item.get('active_pids')}" for item in active_jobs
            )
            return ReconciliationDecision(
                action=ACTION_BLOCK_UNKNOWN,
                reason="MULTIPLE_ACTIVE_JOBS",
                job_id=str(job_id) if job_id else None,
                reconciled_state="running",
                submission_stage=STAGE_UNKNOWN,
                evidence=details[:700],
            )

        retry_candidate: dict[str, Any] | None = None
        completed_candidate: dict[str, Any] | None = None
        for observation in observations:
            observed_state = observation.get("state")
            observed_record = observation.get("record") or {}
            observed_id = str(observation.get("job_id") or "")
            same_identity = _intent_matches_cli_job(
                record, observed_record, model_id=model_id, input_signature=input_sig
            )
            if observed_state in {"DEAD_NO_OUTPUT", "DEAD_OUTPUT_AMBIGUOUS"}:
                observation = recover_cli_job_session_export(root, observation)
                observed_state = observation.get("state")
            if observed_state == "DEAD_NO_OUTPUT":
                retired = mark_cli_job_interrupted(root, observed_id, observation)
                if not retired.get("reconciled"):
                    return ReconciliationDecision(
                        action=ACTION_BLOCK_UNKNOWN,
                        reason="DEAD_JOB_FINALIZATION_UNCONFIRMED",
                        job_id=observed_id,
                        reconciled_state="outcome_unknown",
                        submission_stage=STAGE_UNKNOWN,
                        evidence=str(retired.get("reason") or "Job changed during finalization")[:500],
                    )
                if str(job_id or "") == observed_id and same_identity:
                    retry_candidate = observation
            elif observed_state == "COMPLETED_RESULT_RECOVERED":
                if same_identity:
                    if not persist_observed_job_result(root, observation):
                        return ReconciliationDecision(
                            action=ACTION_BLOCK_UNKNOWN,
                            reason="COMPLETED_SAME_IDENTITY_RECOVERY_PERSIST_FAILED",
                            job_id=observed_id,
                            reconciled_state="completed",
                            submission_stage=STAGE_UNKNOWN,
                            evidence="verified result could not be saved to its own Job directory with an immutable receipt",
                        )
                    if not (observation.get("artifact_ready") or observation.get("result_path_ready")):
                        return ReconciliationDecision(
                            action=ACTION_BLOCK_UNKNOWN,
                            reason="COMPLETED_RECOVERED_RESULT_NOT_CONSUMABLE",
                            job_id=observed_id,
                            reconciled_state="completed",
                            submission_stage=STAGE_UNKNOWN,
                            evidence=(
                                f"same-identity result was preserved at {observation.get('recovered_result_path')}; "
                                f"receipt={observation.get('recovery_receipt_path')}; the existing artifact handoff cannot consume this copy, "
                                "so no duplicate Worker may be dispatched or falsely marked ready"
                            )[:700],
                        )
                    completed_candidate = observation
                elif _cli_job_output_conflicts_intent(record, observed_record):
                    if not persist_observed_job_result(root, observation):
                        return ReconciliationDecision(
                            action=ACTION_BLOCK_UNKNOWN,
                            reason="COMPLETED_OLD_JOB_RESULT_PRESERVATION_FAILED",
                            job_id=observed_id,
                            reconciled_state="outcome_unknown",
                            submission_stage=STAGE_UNKNOWN,
                            evidence="verified old result could not be preserved in its own Job directory without overwriting existing files",
                        )
                    return ReconciliationDecision(
                        action=ACTION_BLOCK_UNKNOWN,
                        reason="COMPLETED_DIFFERENT_IDENTITY_OUTPUT_PATH_CONFLICT",
                        job_id=observed_id,
                        reconciled_state="completed",
                        submission_stage=STAGE_UNKNOWN,
                        evidence="different-identity result was preserved in its Job directory, but its output path overlaps this intent",
                    )
                elif not persist_observed_job_result(root, observation):
                    return ReconciliationDecision(
                        action=ACTION_BLOCK_UNKNOWN,
                        reason="COMPLETED_OLD_JOB_RESULT_PRESERVATION_FAILED",
                        job_id=observed_id,
                        reconciled_state="outcome_unknown",
                        submission_stage=STAGE_UNKNOWN,
                        evidence="verified old result could not be preserved in its own Job directory without overwriting existing files",
                    )
            elif observed_state == "DEAD_OUTPUT_AMBIGUOUS":
                if same_identity or _cli_job_output_conflicts_intent(record, observed_record):
                    return ReconciliationDecision(
                        action=ACTION_BLOCK_UNKNOWN,
                        reason="DEAD_OUTPUT_AMBIGUOUS",
                        job_id=observed_id,
                        reconciled_state="outcome_unknown",
                        submission_stage=STAGE_UNKNOWN,
                        evidence=(
                            f"dead Job {observed_id} has unverified output evidence ({observation.get('reason')}); "
                            "same identity or output path conflict prevents retry"
                        )[:700],
                    )
            elif observed_state in {"TERMINAL_FAILED", "TERMINAL_INTERRUPTED", "TERMINAL_CANCELLED"}:
                continue

        if active_jobs:
            active_job = active_jobs[0]
            active_record = active_job.get("record") or {}
            same_identity = _intent_matches_cli_job(
                record, active_record, model_id=model_id, input_signature=input_sig
            )
            if completed_candidate is not None:
                return ReconciliationDecision(
                    action=ACTION_BLOCK_UNKNOWN,
                    reason="ACTIVE_AND_COMPLETED_SAME_SLOT_IDENTITY_CONFLICT",
                    job_id=str(active_job.get("job_id")),
                    reconciled_state="running",
                    submission_stage=STAGE_UNKNOWN,
                    evidence=f"active Job {active_job.get('job_id')} coexists with completed same-identity Job {completed_candidate.get('job_id')}",
                )
            if same_identity:
                return ReconciliationDecision(
                    action=ACTION_RESUME_JOB,
                    reason="ACTIVE_VERIFIED_SLOT_JOB",
                    job_id=str(active_job.get("job_id")),
                    reconciled_state="running",
                    submission_stage=STAGE_SUBMITTED,
                    evidence=f"same-slot Job {active_job.get('job_id')} has a verified live process tree",
                )
            return ReconciliationDecision(
                action=ACTION_BLOCK_UNKNOWN,
                reason="SLOT_OCCUPIED_BY_DIFFERENT_ACTIVE_IDENTITY",
                job_id=str(active_job.get("job_id")),
                reconciled_state="running",
                submission_stage=STAGE_UNKNOWN,
                evidence=(
                    f"verified active Job {active_job.get('job_id')} occupies worker_slot={worker_slot!r} "
                    f"with model_id={active_record.get('model_id')!r}, "
                    f"input_signature={active_record.get('input_signature')!r}; no second Worker may start"
                )[:700],
            )

        if completed_candidate is not None:
            return ReconciliationDecision(
                action=ACTION_RESUME_JOB,
                reason="COMPLETED_SLOT_JOB_RESULT_RECOVERED",
                job_id=str(completed_candidate.get("job_id")),
                reconciled_state="completed",
                submission_stage=STAGE_SUBMITTED,
                evidence=f"same-identity Job {completed_candidate.get('job_id')} has a job-bound result with a verified SHA-256",
            )
        if retry_candidate is not None:
            return ReconciliationDecision(
                action=ACTION_RETRY_NEW_ATTEMPT,
                reason="DEAD_NO_OUTPUT_SLOT_WIDE_CONFIRMED",
                job_id=str(retry_candidate.get("job_id")),
                reconciled_state="interrupted",
                submission_stage=STAGE_FAILED,
                evidence="the persisted Job and its Supervisor/CLI process tree are confirmed absent; no output handoff exists",
            )

    # Case 1: Persisted job_id exists (SUBMITTED). This remains a compatibility
    # path for remote/dummy clients when no local cli_jobs directory exists.
    if job_id:
        job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / str(job_id)
        remote_state = None
        if client is not None and hasattr(client, "job_status"):
            try:
                status_info = client.job_status(job_id=job_id, raw_root=str(root))
                if isinstance(status_info, dict):
                    remote_state = status_info.get("state") or status_info.get("terminal_state")
            except Exception:
                remote_state = None

        try:
            job_data = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            job_data = {}
        if _valid_ready_worker_artifact(job_data, expected_job_id=str(job_id)):
            return ReconciliationDecision(
                action=ACTION_RESUME_JOB,
                reason="MATCHING_WORKER_ARTIFACT_READY",
                job_id=str(job_id),
                reconciled_state=remote_state or "outcome_unknown",
                submission_stage=STAGE_SUBMITTED,
                evidence=f"job {job_id} has a ready artifact matching role/model/input signature and content SHA-256",
            )

        no_out = reconcile_dead_no_output_attempt(job_dir=job_dir)
        if no_out.get("reconciled"):
            return ReconciliationDecision(
                action=ACTION_RETRY_NEW_ATTEMPT,
                reason="DEAD_PID_READONLY_NO_TEXT_OUTPUT",
                job_id=str(job_id),
                reconciled_state="interrupted",
                submission_stage=STAGE_FAILED,
                evidence=f"job {job_id} and its Supervisor/CLI child are absent; prior Job record retained",
            )

        if client is not None and callable(getattr(client, "cancel_worker", None)):
            try:
                stopped = client.cancel_worker(job_id=str(job_id), raw_root=str(root))
            except Exception as exc:
                return ReconciliationDecision(
                    action=ACTION_BLOCK_UNKNOWN,
                    reason="WORKER_TERMINATION_FAILED",
                    job_id=str(job_id),
                    reconciled_state=remote_state or "outcome_unknown",
                    submission_stage=STAGE_UNKNOWN,
                    evidence=f"job {job_id} cancellation raised {type(exc).__name__}: {str(exc)[:240]}",
                )
            if isinstance(stopped, dict) and (
                stopped.get("artifact_ready") or stopped.get("result_recovered") or stopped.get("state") == "completed"
            ):
                return ReconciliationDecision(
                    action=ACTION_RESUME_JOB,
                    reason="WORKER_RESULT_RECOVERED_BEFORE_TERMINATION",
                    job_id=str(job_id),
                    reconciled_state=stopped.get("state") or remote_state or "outcome_unknown",
                    submission_stage=STAGE_SUBMITTED,
                    evidence=f"job {job_id} yielded a matching ready result; no replacement dispatched",
                )
            if isinstance(stopped, dict) and stopped.get("terminated") is True and stopped.get("state") == "interrupted":
                return ReconciliationDecision(
                    action=ACTION_RETRY_NEW_ATTEMPT,
                    reason="WORKER_PROCESS_TREE_STOPPED",
                    job_id=str(job_id),
                    reconciled_state="interrupted",
                    submission_stage=STAGE_FAILED,
                    evidence=f"job {job_id} Supervisor and CLI process tree confirmed stopped",
                )
            detail = stopped.get("error") if isinstance(stopped, dict) else "cancellation returned no verifiable status"
            return ReconciliationDecision(
                action=ACTION_BLOCK_UNKNOWN,
                reason="WORKER_PROCESS_OWNERSHIP_OR_TERMINATION_UNCONFIRMED",
                job_id=str(job_id),
                reconciled_state=(stopped.get("state") if isinstance(stopped, dict) else None) or remote_state or "outcome_unknown",
                submission_stage=STAGE_UNKNOWN,
                evidence=str(detail)[:400],
            )

        if remote_state in ("failed", "interrupted", "cancelled"):
            return ReconciliationDecision(
                action=ACTION_RETRY_NEW_ATTEMPT,
                reason="REMOTE_JOB_TERMINAL_FAILED",
                job_id=str(job_id),
                reconciled_state=remote_state,
                submission_stage=STAGE_FAILED,
                evidence=f"job {job_id} terminal state={remote_state}",
            )
        return ReconciliationDecision(
            action=ACTION_RESUME_JOB,
            reason="PERSISTED_JOB_ID",
            job_id=str(job_id),
            reconciled_state=remote_state,
            submission_stage=STAGE_SUBMITTED,
            evidence=f"resuming persisted job_id={job_id}",
        )

    # Case 2: Pre-submission proof is considered only after no different live
    # or ambiguous same-slot Job has been found.
    if (
        record.get("submission_stage") == STAGE_REJECTED_BEFORE_SUBMISSION
        or record.get("error_category") == "PRE_SUBMISSION_REJECTED"
        or record.get("process_started") is False
        or is_proven_pre_submission_error(err_msg)
    ):
        return ReconciliationDecision(
            action=ACTION_RETRY_NEW_ATTEMPT,
            reason="PROVEN_PRE_SUBMISSION_REJECTION",
            submission_stage=STAGE_REJECTED_BEFORE_SUBMISSION,
            evidence=err_msg[:200] or "explicit pre-submission flag after slot-wide reconciliation",
        )

    # Case 3: Exact-identity compatibility scan (slot-wide scan above already
    # examined every different-identity candidate and established slot safety).
    cli_matches, cli_scan_ok = _scan_local_cli_jobs_with_status(
        root,
        worker_slot=worker_slot,
        input_signature=input_sig,
        model_id=model_id,
        role=record.get("role"),
    )
    if cli_matches:
        latest = cli_matches[-1]
        matched_job_id = latest.get("job_id")
        matched_state = latest.get("state")
        if matched_job_id and matched_state in ("starting", "running", "completed"):
            return ReconciliationDecision(
                action=ACTION_RESUME_JOB,
                reason="RECONCILED_LOCAL_CLI_JOB",
                job_id=matched_job_id,
                reconciled_state=matched_state,
                submission_stage=STAGE_SUBMITTED,
                evidence=f"matched local cli_job {matched_job_id} after slot-wide process/output inspection",
            )
        if matched_state in ("failed", "interrupted", "cancelled"):
            return ReconciliationDecision(
                action=ACTION_RETRY_NEW_ATTEMPT,
                reason="RECONCILED_FAILED_CLI_JOB",
                job_id=matched_job_id,
                reconciled_state=matched_state,
                submission_stage=STAGE_FAILED,
                evidence=f"matched terminal local cli_job {matched_job_id} (state={matched_state})",
            )

    # Case 4: Reconcile against local diagnostics logs.
    diag_ok, diag_evidence = _scan_diagnostics_pre_submission(diagnostics_dir, model_id=model_id)
    if diag_ok:
        return ReconciliationDecision(
            action=ACTION_RETRY_NEW_ATTEMPT,
            reason="RECONCILED_PRE_SUBMISSION_FROM_LOGS",
            submission_stage=STAGE_REJECTED_BEFORE_SUBMISSION,
            evidence=diag_evidence,
        )

    if (
        record.get("state") in ("outcome_unknown", "starting")
        and not record.get("job_id")
        and cli_scan_ok
        and not cli_matches
        and not record.get("pid")
        and not record.get("process_started")
    ):
        return ReconciliationDecision(
            action=ACTION_RETRY_NEW_ATTEMPT,
            reason="LEGACY_UNKNOWN_NO_CLI_JOB_RECORD",
            submission_stage=STAGE_REJECTED_BEFORE_SUBMISSION,
            evidence="verified same-identity scan found no Job after a slot-wide scan",
        )

    return ReconciliationDecision(
        action=ACTION_BLOCK_UNKNOWN,
        reason="UNRESOLVED_UNKNOWN_INTENT",
        submission_stage=STAGE_UNKNOWN,
        evidence="no job_id, no matching local cli_job record, and no pre-submission proof",
    )


def _valid_ready_worker_artifact(job_data: dict[str, Any], *, expected_job_id: str) -> bool:
    """Verify a Worker ready marker against exact job role/model/input and staged bytes."""
    if not isinstance(job_data, dict) or str(job_data.get("job_id") or "") != expected_job_id:
        return False
    final_raw = job_data.get("artifact_path")
    role, model_id, input_signature = job_data.get("role"), job_data.get("model_id"), job_data.get("input_signature")
    if not final_raw or not role or not model_id or not input_signature:
        return False
    try:
        final = Path(str(final_raw))
        staging = final.with_name(final.name + ".worker.tmp")
        ready_path = final.with_name(final.name + ".worker.ready.json")
        marker = json.loads(ready_path.read_text(encoding="utf-8"))
        data = staging.read_bytes()
        data.decode("utf-8")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return bool(
        isinstance(marker, dict)
        and marker.get("protocol") == "wechat-worker-artifact-v1"
        and marker.get("schema_version") == 1
        and marker.get("ready") is True
        and marker.get("role") == role
        and marker.get("model_id") == model_id
        and marker.get("input_signature") == input_signature
        and marker.get("size_bytes") == len(data)
        and marker.get("content_sha256") == hashlib.sha256(data).hexdigest()
        and data.strip()
    )


def _atomic_update_job_record(job_file: Path, payload: dict[str, Any]) -> None:
    temporary = job_file.with_name(f".{job_file.name}.recovery.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(job_file)


def reconcile_dead_no_output_attempt(
    *,
    job_dir: Path,
    pid_running_fn: Any = None,
) -> dict[str, Any]:
    """Retire only a slot-wide observer result of DEAD_NO_OUTPUT."""
    job_id = job_dir.name
    project_root = job_dir.parents[4]
    try:
        from scripts.opencode_cli_runner import (
            inspect_cli_job_lifecycle,
            mark_cli_job_interrupted,
            recover_cli_job_session_export,
        )
    except Exception:
        return {"reconciled": False, "state": "outcome_unknown", "reason": "slot_observer_unavailable"}
    observation = inspect_cli_job_lifecycle(project_root, job_id, pid_running_fn=pid_running_fn)
    if observation.get("state") in {"DEAD_NO_OUTPUT", "DEAD_OUTPUT_AMBIGUOUS"}:
        observation = recover_cli_job_session_export(project_root, observation)
    if observation.get("state") != "DEAD_NO_OUTPUT":
        return {
            "reconciled": False,
            "state": "outcome_unknown",
            "reason": str(observation.get("reason") or observation.get("state") or "job_not_dead_no_output"),
            "observation_state": observation.get("state"),
        }
    result = mark_cli_job_interrupted(project_root, job_id, observation, pid_running_fn=pid_running_fn)
    if not result.get("reconciled"):
        return {
            "reconciled": False,
            "state": "outcome_unknown",
            "reason": str(result.get("reason") or "atomic_job_finalization_failed"),
        }
    return {
        **result,
        "events_path": observation.get("events_path"),
        "tool_count": None,
        "reconciled_at": result.get("reconciled_at"),
    }
