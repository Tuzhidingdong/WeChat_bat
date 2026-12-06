from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path


DEFAULT_RETENTION_DAYS = 7
ACTIVE_JOB_STATES = {"running", "waiting", "pending", "starting", "queued"}


@dataclass(frozen=True)
class CleanupTarget:
    relative_path: str
    kind: str  # "dir_children" | "archived_opencode" | "logs"
    protected_names: tuple[str, ...] = ()


CLEANUP_TARGETS: tuple[CleanupTarget, ...] = (
    CleanupTarget("data/autonomous_runs", "dir_children"),
    CleanupTarget("data/daily_runs", "dir_children"),
    CleanupTarget("data/literature_cache", "dir_children"),
    CleanupTarget("data/runtime/opencode/cli_jobs", "cli_jobs"),
    CleanupTarget("data/runtime/opencode", "archived_opencode"),
    CleanupTarget("data/runtime/delivery_screenshots", "dir_children"),
    CleanupTarget("data/runtime/failure_bundles", "dir_children"),
    CleanupTarget("logs/launcher", "dir_children"),
    CleanupTarget("data/logs", "dir_children", protected_names=("analytics_scheduler.log",)),
)


def _latest_mtime(path: Path) -> float:
    """Return the newest mtime across a file or directory tree without following symlinks."""
    try:
        latest = path.lstat().st_mtime
    except OSError:
        return 0.0
    if path.is_symlink() or not path.is_dir():
        return latest
    for root, dirs, files in os.walk(path, followlinks=False):
        root_path = Path(root)
        for name in dirs + files:
            child = root_path / name
            try:
                mtime = child.lstat().st_mtime
                if mtime > latest:
                    latest = mtime
            except OSError:
                continue
    return latest


def _is_active_cli_job(job_dir: Path) -> bool:
    job_json = job_dir / "job.json"
    if not job_json.is_file():
        return False
    try:
        data = json.loads(job_json.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    state = str(data.get("state") or "").strip().lower()
    return state in ACTIVE_JOB_STATES


def _handle_remove_readonly(func, path, _exc_info) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _remove_entry(entry: Path) -> tuple[bool, int]:
    """Remove a file or directory tree, returning (removed, freed_bytes)."""
    freed = 0
    if entry.is_symlink() or entry.is_file():
        try:
            freed = entry.lstat().st_size
            entry.unlink()
            return True, freed
        except OSError:
            return False, 0
    if entry.is_dir():
        for root, _dirs, files in os.walk(entry, followlinks=False):
            for fname in files:
                try:
                    freed += (Path(root) / fname).lstat().st_size
                except OSError:
                    pass
        try:
            shutil.rmtree(entry, onerror=_handle_remove_readonly)
            return not entry.exists(), freed
        except OSError:
            return False, 0
    return False, 0


def cleanup_old_history(
    repo_root: Path,
    *,
    days: int = DEFAULT_RETENTION_DAYS,
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, object]:
    """Delete ephemeral run/cache/log history older than `days` days from allowlisted dirs."""
    if days < 1:
        raise ValueError("Retention days must be at least 1.")
    root = repo_root.resolve()
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - (days * 86400)

    removed_paths: list[str] = []
    skipped_active: list[str] = []
    failed_paths: list[str] = []
    freed_bytes = 0

    for target in CLEANUP_TARGETS:
        base_dir = root / target.relative_path
        if not base_dir.is_dir() or base_dir.is_symlink():
            continue

        for entry in sorted(base_dir.iterdir(), key=lambda p: p.name):
            if entry.name in target.protected_names:
                continue
            if target.kind == "archived_opencode" and not entry.name.startswith("_archived"):
                continue
            if entry.is_symlink():
                continue

            if target.kind == "cli_jobs" and entry.is_dir() and _is_active_cli_job(entry):
                skipped_active.append(str(entry.relative_to(root)))
                continue

            if _latest_mtime(entry) >= cutoff:
                continue

            rel = str(entry.relative_to(root))
            if dry_run:
                removed_paths.append(rel)
                continue

            ok, entry_bytes = _remove_entry(entry)
            if ok:
                removed_paths.append(rel)
                freed_bytes += entry_bytes
            else:
                failed_paths.append(rel)

    return {
        "retention_days": days,
        "dry_run": dry_run,
        "removed_count": len(removed_paths),
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "removed_paths": removed_paths,
        "skipped_active": skipped_active,
        "failed_paths": failed_paths,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean up ephemeral run history, logs, and literature cache older than N days."
    )
    parser.add_argument("--days", type=int, default=DEFAULT_RETENTION_DAYS, help="Retention window in days (default: 7).")
    parser.add_argument("--dry-run", action="store_true", help="List items that would be removed without deleting.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    args = parser.parse_args(argv)

    summary = cleanup_old_history(args.repo_root, days=args.days, dry_run=args.dry_run)
    print(
        f"[Cleanup] retention_days={summary['retention_days']} dry_run={summary['dry_run']} "
        f"removed={summary['removed_count']} freed_mb={summary['freed_mb']} "
        f"skipped_active={len(summary['skipped_active'])} failed={len(summary['failed_paths'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
