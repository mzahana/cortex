"""Retention for generated job outputs (project ZIPs, report PDFs, label
sheets, expense packs, audit checklists) — so they never pile up on the NAS.

Every one of these files can be regenerated from the data at any time; none
is a record in its own right. Before this module nothing ever deleted them, so
every click of "Prepare download" left another full copy of a project's
documents (hundreds of MB for a large project) on the media volume forever —
including copies nobody could reach any more because the user navigated away
before the job finished.

Two rules, both applied per **(job type, user, project/order)** — never across
users, because a `Job` is private to whoever created it (`apps.jobs.api`), so
one person preparing a ZIP must never delete a file a colleague is about to
download:

1. **Keep only the newest.** When a job succeeds, that user's OLDER outputs
   of the same kind for the same project/order are deleted at once
   (`supersede_older_results`, called from `Job.mark_succeeded`).
2. **Expire after `GENERATED_FILE_RETENTION_DAYS`** (default 7). A nightly
   beat task (`apps.jobs.tasks.purge_generated_files`) deletes anything older,
   and re-applies rule 1 so outputs that piled up before this existed are
   cleared too.

Safety: only a key under one of `GENERATED_PREFIXES` is ever deleted. User
uploads (asset photos, invoice/receipt scans, project documents, import
sources) live under other prefixes and are untouchable from here even if a
`Job` row were somehow to point at one. A job that is still queued/running is
never touched. The `Job` row itself is kept (it is the audit-adjacent record
that the export happened); only its file is removed and `result_key` cleared,
which makes `download_url` null.
"""

from __future__ import annotations

import logging
import posixpath
from datetime import timedelta

from django.conf import settings
from django.core.files.storage import default_storage
from django.utils import timezone

logger = logging.getLogger(__name__)

#: Storage prefixes written by the generators (`save_project_archive`,
#: `save_project_report_pdf`, `save_label_pdf`, `save_order_pack_pdf`,
#: `save_checklist_pdf`). Anything else is never deleted by this module.
GENERATED_PREFIXES = (
    "project-archives/",
    "project-reports/",
    "labels/",
    "expense-packs/",
    "audit-checklists/",
)


def retention_days() -> int:
    """Clamped to >= 1: 0 or a negative value would delete even the newest
    file of every group on each nightly run — never what anyone meant."""
    return max(1, int(getattr(settings, "GENERATED_FILE_RETENTION_DAYS", 7)))


def retention() -> timedelta:
    return timedelta(days=retention_days())


def stale_after() -> timedelta:
    """How long a job may sit queued/running before it is certainly dead.

    Celery hard-kills any task at `CELERY_TASK_TIME_LIMIT`, and an OOM kill,
    a lost broker message or a container recreated mid-task (every deploy)
    all end a job WITHOUT reaching `mark_failed` — it would otherwise say
    "running" forever. The limit plus a generous margin for queueing.
    """
    limit = int(getattr(settings, "CELERY_TASK_TIME_LIMIT", 300))
    return timedelta(seconds=limit) + timedelta(minutes=10)


def is_stale(job, now=None) -> bool:
    from .models import Job

    now = now or timezone.now()
    return job.status in (Job.Status.QUEUED, Job.Status.RUNNING) and (
        job.created_at < now - stale_after()
    )


def _is_generated_key(key: str) -> bool:
    """Under a generated prefix AND already normalised — so `labels/../x`
    can never reach a user upload, whatever ends up in `result_key`."""
    return key.startswith(GENERATED_PREFIXES) and "\\" not in key and posixpath.normpath(key) == key


def _scope(job) -> object:
    """What "the same thing" means for rule 1: the project or order the
    output was generated for. Label sheets have neither — one per user."""
    params = job.params or {}
    return params.get("project_id") or params.get("order_id")


def discard_result(job) -> bool:
    """Delete `job`'s output file and clear its pointer. Never raises: a
    storage hiccup costs one stale file, never a failed job or a failed
    nightly sweep. Returns whether the row was changed."""
    key = job.result_key or ""
    if not _is_generated_key(key):
        return False
    try:
        default_storage.delete(key)
    except Exception:  # noqa: BLE001 - see docstring
        logger.exception("generated-file cleanup: could not delete %s", key)
        return False
    job.result_key = ""
    job.result_filename = ""
    job.result_content_type = ""
    try:
        job.save(
            update_fields=["result_key", "result_filename", "result_content_type", "updated_at"]
        )
    except Exception:  # noqa: BLE001 - see docstring
        # The file is gone either way; `latest_exports` and the download view
        # already treat a missing file as nothing to offer.
        logger.exception("generated-file cleanup: could not clear job %s", job.pk)
    return True


def supersede_older_results(job) -> int:
    """Rule 1 for a job that just succeeded. Must run inside the job's
    `tenant_context` (it always does: it is called from the task that ran the
    job). Returns the number of files removed. Never raises: it runs inside
    `Job.mark_succeeded`, after the job is committed as SUCCEEDED, and every
    task's broad `except` would otherwise turn a finished export into
    "failed" over a housekeeping hiccup."""
    try:
        return _supersede_older_results(job)
    except Exception:  # noqa: BLE001 - see docstring
        logger.exception("generated-file cleanup: supersede failed for job %s", job.pk)
        return 0


def _supersede_older_results(job) -> int:
    from .models import Job

    if not job.result_key or job.created_by_id is None:
        return 0
    scope = _scope(job)
    older = Job.objects.filter(
        job_type=job.job_type,
        created_by_id=job.created_by_id,
        status=Job.Status.SUCCEEDED,
        created_at__lt=job.created_at,
    ).exclude(result_key="")
    removed = 0
    for candidate in older:
        if _scope(candidate) == scope and discard_result(candidate):
            removed += 1
    return removed


def fail_stale_jobs(now=None) -> int:
    """Mark queued/running jobs that can no longer be alive (`stale_after`)
    as FAILED, for the CURRENT tenant, so the UI offers "Try again" instead
    of a spinner that never ends. Returns how many were marked."""
    from .models import Job

    now = now or timezone.now()
    stale = Job.objects.filter(
        status__in=(Job.Status.QUEUED, Job.Status.RUNNING),
        created_at__lt=now - stale_after(),
    )
    marked = 0
    for job in stale:
        job.mark_failed(error="Interrupted before it finished. Please start it again.")
        marked += 1
    return marked


def purge_tenant(now=None) -> int:
    """Both rules for the CURRENT tenant (caller sets `tenant_context`), plus
    closing out jobs that died mid-run. Returns the number of files removed."""
    from .models import Job

    now = now or timezone.now()
    fail_stale_jobs(now)
    finished = (
        Job.objects.filter(status__in=(Job.Status.SUCCEEDED, Job.Status.FAILED))
        .exclude(result_key="")
        .order_by("-created_at")
    )
    removed = 0
    newest_seen: set[tuple] = set()
    cutoff = now - retention()
    for job in finished:
        group = (job.job_type, job.created_by_id, _scope(job))
        expired = job.created_at < cutoff
        superseded = group in newest_seen
        newest_seen.add(group)
        if (expired or superseded) and discard_result(job):
            removed += 1
    return removed
