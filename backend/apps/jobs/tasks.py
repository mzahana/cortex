"""Beat-scheduled housekeeping for `Job` outputs — see `apps.jobs.cleanup`."""

from __future__ import annotations

from celery import shared_task

from apps.tenancy.context import tenant_context

from .cleanup import purge_tenant


@shared_task(name="apps.jobs.purge_generated_files")
def purge_generated_files() -> int:
    """Nightly: delete generated outputs older than the retention period and
    any older copies superseded by a newer one, per tenant (RLS: every query
    runs inside that tenant's `tenant_context`, same per-tenant loop as
    `apps.reservations.tasks.expire_stale_reservations`). Returns the number
    of files removed."""
    from apps.tenancy.models import Tenant

    removed = 0
    for tenant in Tenant.objects.all():
        with tenant_context(tenant.id):
            removed += purge_tenant()
    return removed
