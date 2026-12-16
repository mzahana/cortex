"""Retention for generated job outputs (`apps.jobs.cleanup`): generated ZIPs
and PDFs must not pile up on the NAS, and the cleanup must never touch a user
upload, a running job, or another user's file.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from apps.common.tests.factories import TenantFactory, UserFactory
from apps.jobs.cleanup import purge_tenant
from apps.jobs.models import Job
from apps.jobs.tasks import purge_generated_files
from apps.tenancy.context import tenant_context

pytestmark = pytest.mark.django_db


def _job(tenant, user, *, job_type="project_archive_zip", project_id=2, age_days=0, **kwargs):
    """A job with a real stored output, created `age_days` ago."""
    job = Job.all_objects.create(
        tenant=tenant,
        job_type=job_type,
        created_by=user,
        params={"project_id": project_id} if project_id else {},
        status=kwargs.pop("status", Job.Status.QUEUED),
    )
    Job.all_objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(days=age_days))
    job.refresh_from_db()
    return job


def _succeed(job, prefix="project-archives"):
    key = default_storage.save(f"{prefix}/{job.tenant_id}/{job.id}.zip", ContentFile(b"ZIP"))
    with tenant_context(job.tenant_id):
        job.mark_succeeded(
            result_key=key, result_filename="a.zip", result_content_type="application/zip"
        )
    job.refresh_from_db()
    return key


class TestKeepOnlyTheNewest:
    def test_a_new_zip_replaces_the_users_previous_one_for_that_project(self):
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        old = _job(tenant, user, age_days=1)
        old_key = _succeed(old)
        new = _job(tenant, user)
        new_key = _succeed(new)

        old.refresh_from_db()
        assert not default_storage.exists(old_key)
        assert old.result_key == ""
        assert old.status == Job.Status.SUCCEEDED  # the record of the export stays
        assert default_storage.exists(new_key)

    def test_other_users_projects_and_kinds_are_untouched(self):
        tenant = TenantFactory()
        user, colleague = UserFactory(tenant=tenant), UserFactory(tenant=tenant)
        colleagues = _job(tenant, colleague, age_days=1)
        other_project = _job(tenant, user, project_id=3, age_days=1)
        report = _job(tenant, user, job_type="project_report_pdf", age_days=1)
        keys = [_succeed(colleagues), _succeed(other_project), _succeed(report, "project-reports")]

        _succeed(_job(tenant, user))

        assert all(default_storage.exists(k) for k in keys)


class TestNightlySweep:
    def test_files_older_than_the_retention_are_deleted(self, settings):
        settings.GENERATED_FILE_RETENTION_DAYS = 7
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        stale = _job(tenant, user, project_id=5, age_days=8)
        fresh = _job(tenant, user, project_id=6, age_days=6)
        stale_key, fresh_key = _succeed(stale), _succeed(fresh)

        assert purge_generated_files() == 1

        assert not default_storage.exists(stale_key)
        assert default_storage.exists(fresh_key)

    def test_older_copies_that_piled_up_before_this_existed_are_cleared(self):
        """Rows written before 0.18.3 never went through the keep-newest rule;
        the sweep applies it to them."""
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        keys = []
        for age in (3, 2, 1):
            job = _job(tenant, user, age_days=age)
            key = default_storage.save(
                f"project-archives/{tenant.id}/{job.id}.zip", ContentFile(b"Z")
            )
            Job.all_objects.filter(pk=job.pk).update(status=Job.Status.SUCCEEDED, result_key=key)
            keys.append(key)

        with tenant_context(tenant.id):
            assert purge_tenant() == 2

        assert [default_storage.exists(k) for k in keys] == [False, False, True]

    def test_running_jobs_are_never_touched(self, settings):
        """A job genuinely in progress (well inside the task time limit) keeps
        its file even when its project has other, older outputs."""
        settings.GENERATED_FILE_RETENTION_DAYS = 1
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        running = _job(tenant, user)
        Job.all_objects.filter(pk=running.pk).update(
            status=Job.Status.RUNNING, result_key="project-archives/x/partial.zip"
        )
        default_storage.save("project-archives/x/partial.zip", ContentFile(b"Z"))

        purge_generated_files()

        running.refresh_from_db()
        assert running.status == Job.Status.RUNNING
        assert default_storage.exists("project-archives/x/partial.zip")

    def test_a_user_upload_is_never_deleted_even_if_a_job_pointed_at_it(self, settings):
        settings.GENERATED_FILE_RETENTION_DAYS = 0
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        upload = default_storage.save("attachments/1/receipt.pdf", ContentFile(b"UPLOAD"))
        job = _job(tenant, user, age_days=30)
        Job.all_objects.filter(pk=job.pk).update(status=Job.Status.SUCCEEDED, result_key=upload)

        purge_generated_files()

        assert default_storage.exists(upload)

    def test_each_tenant_is_swept_and_only_its_own_rows(self, settings):
        settings.GENERATED_FILE_RETENTION_DAYS = 7
        tenant_a, tenant_b = TenantFactory(), TenantFactory()
        old_a = _job(tenant_a, UserFactory(tenant=tenant_a), age_days=9)
        old_b = _job(tenant_b, UserFactory(tenant=tenant_b), age_days=9)
        key_a, key_b = _succeed(old_a), _succeed(old_b)

        with tenant_context(tenant_a.id):
            purge_tenant()
        assert not default_storage.exists(key_a)
        assert default_storage.exists(key_b)

        purge_generated_files()
        assert not default_storage.exists(key_b)

    def test_a_storage_error_skips_one_file_and_never_fails_the_sweep(self, monkeypatch, settings):
        settings.GENERATED_FILE_RETENTION_DAYS = 0
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        _succeed(_job(tenant, user, age_days=2))

        def _boom(key):
            raise OSError("volume hiccup")

        monkeypatch.setattr(default_storage, "delete", _boom)
        assert purge_generated_files() == 0


class TestReviewFindings:
    """Code-review findings on the 0.18.3 cleanup, each pinned by a test."""

    def test_a_job_that_died_mid_run_is_closed_out_by_the_sweep(self, settings):
        settings.CELERY_TASK_TIME_LIMIT = 300
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        dead = _job(tenant, user, status=Job.Status.RUNNING, age_days=1)
        alive = _job(tenant, user, project_id=9, status=Job.Status.RUNNING)

        purge_generated_files()

        dead.refresh_from_db()
        alive.refresh_from_db()
        assert dead.status == Job.Status.FAILED
        assert "start it again" in dead.error
        assert alive.status == Job.Status.RUNNING

    def test_cleanup_trouble_never_turns_a_finished_job_into_a_failed_one(self, monkeypatch):
        import apps.jobs.cleanup as cleanup

        def _boom(job):
            raise RuntimeError("db hiccup")

        monkeypatch.setattr(cleanup, "_supersede_older_results", _boom)
        tenant = TenantFactory()
        job = _job(tenant, UserFactory(tenant=tenant))

        _succeed(job)

        job.refresh_from_db()
        assert job.status == Job.Status.SUCCEEDED
        assert job.result_key

    def test_a_traversal_key_cannot_reach_a_user_upload(self, settings):
        settings.GENERATED_FILE_RETENTION_DAYS = 1
        tenant = TenantFactory()
        upload = default_storage.save("attachments/7/scan.pdf", ContentFile(b"UPLOAD"))
        job = _job(tenant, UserFactory(tenant=tenant), age_days=30)
        Job.all_objects.filter(pk=job.pk).update(
            status=Job.Status.SUCCEEDED, result_key=f"labels/../{upload}"
        )

        purge_generated_files()

        assert default_storage.exists(upload)

    def test_a_zero_retention_never_deletes_the_newest_file(self, settings):
        settings.GENERATED_FILE_RETENTION_DAYS = 0
        tenant = TenantFactory()
        key = _succeed(_job(tenant, UserFactory(tenant=tenant)))

        purge_generated_files()

        assert default_storage.exists(key)

    def test_label_sheets_are_one_group_per_user(self):
        """Labels carry no project/order id: generating a new sheet replaces
        that user's previous sheet (documented product decision)."""
        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        old = _job(tenant, user, job_type="label_pdf", project_id=None, age_days=1)
        old_key = _succeed(old, "labels")
        _succeed(_job(tenant, user, job_type="label_pdf", project_id=None), "labels")

        assert not default_storage.exists(old_key)

    def test_supersede_runs_through_a_real_archive_task(self):
        from apps.common.tests.factories import ProjectFactory
        from apps.projects.tasks import generate_project_archive_zip

        tenant = TenantFactory()
        user = UserFactory(tenant=tenant)
        project = ProjectFactory(tenant=tenant, code="RT-1")
        keys = []
        for _ in range(2):
            job = Job.all_objects.create(
                tenant=tenant,
                job_type="project_archive_zip",
                created_by=user,
                params={"project_id": project.id},
            )
            generate_project_archive_zip(
                job_id=str(job.id), tenant_id=tenant.id, project_id=project.id, include_report=False
            )
            job.refresh_from_db()
            assert job.status == Job.Status.SUCCEEDED, job.error
            keys.append(job.result_key)

        assert not default_storage.exists(keys[0])
        assert default_storage.exists(keys[1])
