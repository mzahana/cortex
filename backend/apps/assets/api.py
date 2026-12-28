"""Asset endpoints (T1.2): CRUD (no hard delete — `docs/api-and-ui.md` lists
only `GET/PATCH /api/v1/assets/{id}`, no `PUT`/`DELETE`; the lifecycle exit is
the dedicated `retire` action, which RETAINS the row per `docs/data-model.md`
§4), `POST /{id}/retire`, `POST /{id}/attachments`.

Tenant scoping (golden-path step 2): `get_queryset()` builds `Asset.objects...`
(the tenant-scoped, fail-closed manager) fresh per request, never a
class-level `queryset = ...` — same reasoning as `apps.catalog.api`.

RBAC (golden-path step 3): `apps.assets.permissions.AssetPermission` — see
its module docstring for the exact scoped rule per action.

Pagination & search & filters (golden-path step 4, T1.4): `list` supports
bounded `?page`/`?page_size` (default) or `?cursor=` (opt-in, large-set seek
pagination) — see `paginator` below and `apps.common.pagination`. `?search=`
combines FTS (`websearch_to_tsquery('english', ...)` over `search_vector`,
hits `assets_asset_search_vector_gin`) with `pg_trgm` fuzzy matching on
`name`/`serial_number` (`assets_asset_name_trgm`/`_serial_number_trgm`) — see
`AssetSearchFilter`. `?category=`/`?status=`/`?location=`/`?project=`/
`?tag=`/`?is_consumable=` are whitelisted id-equality filters — see
`AssetFilterSet`. `?ordering=` is whitelisted via `ordering_fields` (no
arbitrary column injection). List rows are additionally scope-filtered
per `docs/rbac.md` §1 in `get_queryset()` — see the T1.4 comment there.

Audit (golden-path step 5): `retire` is in `docs/rbac.md` §5's mandatory
audit list — writes an `AuditLog` entry (before/after status, actor, ip) in
the same request/transaction. Also audited: asset CREATE (`asset.create`,
always, here and in the spreadsheet import) and asset EDIT (`asset.edit`,
ONLY when `tracking`/`quantity`/`is_consumable` change, recording only those
three fields before/after). Other field edits and attachment upload are not
audited.

T4.1 — `AssetResolveView`, `GET /api/v1/resolve/{qr_token}`: the scan/label
target. It is a thin `RetrieveAPIView` sharing `_asset_detail_queryset()`
(the tenant-scoped base queryset also used by `AssetViewSet`) and the exact
same `AssetPermission` object-level rule as `retrieve` — see that view for
why an unknown OR cross-tenant token both 404 without ever distinguishing
the two (the tenant-scoped manager silently excludes the other tenant's
row, same as guessing another tenant's numeric id already does).
"""

from __future__ import annotations

import logging
import re

import django_filters as filters
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.core.files.storage import default_storage
from django.db import IntegrityError
from django.db.models import F, Prefetch, Q
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import generics, mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import BaseFilterBackend, OrderingFilter
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response

from apps.audit.services import client_ip, write_audit_log
from apps.common.errors import problem_response
from apps.common.pagination import AssetCursorPagination, BoundedPageNumberPagination
from apps.dashboard.cache import invalidate_tenant_dashboard
from apps.rbac.permission_keys import (
    ASSET_ATTACH,
    ASSET_CREATE,
    ASSET_EDIT,
    ASSET_RETIRE,
    ASSET_VIEW,
)
from apps.rbac.services import get_viewable_project_scope

from .models import Asset, AssetFieldValue, AssetProjectUsage, Attachment
from .permissions import (
    AssetAttachmentPermission,
    AssetPermission,
    AssetProjectUsagePermission,
)
from .serializers import AssetProjectUsageSerializer, AssetSerializer, AttachmentSerializer
from .services import asset_tracking_snapshot, save_attachment_file, validate_attachment_upload

logger = logging.getLogger(__name__)


class AssetFilterSet(filters.FilterSet):
    """`?category=`/`?status=`/`?location=`/`?project=`/`?tag=`/
    `?is_consumable=` (docs/api-and-ui.md's documented Asset list facets,
    T1.4).

    Every FK facet is a plain **id-equality** filter (`NumberFilter`/a custom
    `method=`), deliberately NOT `django_filters`' auto-generated
    `ModelChoiceFilter` from `Meta.fields` dict-notation. That auto-generated
    filter builds its `queryset` kwarg from `Category`/`Location`/`Project`'s
    DEFAULT manager (`TenantScopedManager`) at FILTERSET-CLASS-DEFINITION
    TIME — Django app-loading, long before any request/tenant context exists
    — which would raise `TenantContextError` immediately on startup, exactly
    the crash `apps.catalog.serializers.get_fields()` and
    `apps.catalog.api.get_queryset()` both exist to avoid by deferring
    tenant-scoped queryset construction to request time. A bare id-equality
    filter needs no queryset at all: `AssetViewSet.get_queryset()` already
    returns a tenant-scoped `Asset` base queryset, and every `Asset` row's
    own `category_id`/`location_id`/`project_id`/tag links were themselves
    re-scoped to the caller's tenant at write time (`apps.assets.serializers`)
    — so a category/location/project/tag id belonging to another tenant can
    never match any row here regardless (R4-safe with zero extra validation:
    "doesn't leak" reduces to "matches nothing", the same as any other
    non-existent id).
    """

    category = filters.NumberFilter(field_name="category_id")
    location = filters.NumberFilter(field_name="location_id")
    project = filters.NumberFilter(field_name="project_id")
    # M8: `?unassigned=true` lists general-pool assets (no funding project).
    # `?project=` can't express this — there is no id for "none" — and without
    # it the expense form had no way to offer an unassigned asset, so an asset
    # created without a project could never be expensed anywhere. Same
    # id-equality-style plain filter as the rest (no queryset built at class
    # definition time, see this class's docstring).
    unassigned = filters.BooleanFilter(field_name="project_id", lookup_expr="isnull")
    tag = filters.NumberFilter(method="filter_tag")
    status = filters.ChoiceFilter(choices=Asset.Status.choices)
    is_consumable = filters.BooleanFilter()
    tracking = filters.ChoiceFilter(choices=Asset.Tracking.choices)

    class Meta:
        model = Asset
        fields = [
            "category",
            "location",
            "project",
            "unassigned",
            "tag",
            "status",
            "is_consumable",
            "tracking",
        ]

    def filter_tag(self, queryset, name, value):
        # `TagLink` has `uniq_tag_link_asset_tag` (asset, tag) — at most one
        # matching row per asset, so no `.distinct()` needed to avoid
        # duplicate rows from the join.
        return queryset.filter(tag_links__tag_id=value)


class AssetSearchFilter(BaseFilterBackend):
    """`?search=` (docs/api-and-ui.md: "FTS+fuzzy").

    Partial words match too (search-as-you-type: "pol" finds "Pololu"):
    every typed term is also run as a prefix (`pol:*`) against
    `search_vector`, so it covers tags and custom-field values, and the whole
    string is matched as a case-insensitive substring of `name`/
    `serial_number`. The substring match uses `~*` (`iregex` on an escaped
    literal), not `icontains`, whose `UPPER(..) LIKE` form cannot use the
    trigram indexes. Both are skipped when the query uses websearch operators
    (quotes, `-term`, `or`), so those keep their exact meaning.

    Full-text over `search_vector` via **`websearch_to_tsquery('english',
    :q)`** — the exact config/function T1.3's `assets_asset_search_vector_gin`
    GIN index was built for (a different config makes the index ineligible,
    per that migration's own module docstring) — UNIONed (single query, `OR`)
    with `pg_trgm` fuzzy matching on `name`/`serial_number` via the `%`
    similarity operator (Django's `__trigram_similar` lookup), which is what
    `assets_asset_name_trgm`/`assets_asset_serial_number_trgm` are built to
    serve. One extra `WHERE`/annotation on the existing query — not an extra
    round-trip — so this stays inside the bounded query-count budget T1.4/
    T1.8 assert.

    Relevance: matches are annotated with `SearchRank` (respects the T1.3
    trigger's A/B/B/C name/serial+tags/custom-value weights) and, when the
    caller hasn't asked for a specific `?ordering=`, results are ordered by
    that rank (trigram-only matches rank 0 and fall back to `-created_at`).
    An explicit `?ordering=` always wins — `OrderingFilter` runs its own
    `order_by()` after this backend in `AssetViewSet.filter_backends`.
    """

    search_param = "search"

    def filter_queryset(self, request, queryset, view):
        search = request.query_params.get(self.search_param, "").strip()
        if not search:
            return queryset

        ts_query = SearchQuery(search, config="english", search_type="websearch")
        condition = (
            Q(search_vector=ts_query)
            | Q(name__trigram_similar=search)
            | Q(serial_number__trigram_similar=search)
        )
        rank_query = ts_query

        uses_operators = re.search(r'"|(^|\W)-|(^|\s)or(\s|$)', search, re.IGNORECASE)
        if not uses_operators:
            literal = re.escape(search)
            condition |= Q(name__iregex=literal) | Q(serial_number__iregex=literal)
            # Only letters/digits reach the raw tsquery, so user input can't
            # inject tsquery syntax.
            terms = re.findall(r"[^\W_]+", search)
            if terms:
                prefix_query = SearchQuery(
                    " & ".join(f"{term}:*" for term in terms),
                    config="english",
                    search_type="raw",
                )
                condition |= Q(search_vector=prefix_query)
                rank_query = ts_query | prefix_query

        matched = queryset.filter(condition).annotate(
            rank=SearchRank(F("search_vector"), rank_query)
        )

        if request.query_params.get("ordering"):
            return matched
        return matched.order_by("-rank", "-created_at")


def visible_assets_queryset(request, permission_key: str):
    """Shared "which assets can this request see, as a filterable LIST" base
    queryset: retired-hiding + RBAC row-scope, reused by `AssetViewSet.
    get_queryset` (`list`, `ASSET_VIEW`) and `apps.imports.exports.
    AssetExportView` (`ASSET_EXPORT`) — T6.1's task instructions require the
    export endpoint to "honor the same filters... reuse the existing filter/
    queryset logic... don't duplicate it". Factored out here (not just left
    inline in `AssetViewSet.get_queryset`) so the two endpoints' definition
    of "which assets are visible" can never drift apart.

    Retired-hiding (docs/data-model.md §4: "retire hides from default lists
    but retains the row") and the docs/rbac.md §1 union-of-memberships row
    scope (`get_viewable_project_scope`) are identical regardless of WHICH
    permission key is being checked — only the key itself differs between
    `asset.view` (the asset list) and `asset.export` (the CSV export).
    """
    qs = _asset_detail_queryset().order_by("-created_at")

    include_retired = request.query_params.get("include_retired", "").lower() == "true"
    status_param = request.query_params.get("status")
    if not include_retired and status_param != Asset.Status.RETIRED:
        qs = qs.exclude(status=Asset.Status.RETIRED)

    tenant_wide, project_ids = get_viewable_project_scope(request.user, permission_key)
    if not tenant_wide:
        qs = qs.filter(project_id__in=project_ids) if project_ids else qs.none()
    return qs


def _asset_detail_queryset():
    """Tenant-scoped (`Asset.objects...`, never `all_objects`) base queryset
    for a single-asset detail read, shared by `AssetViewSet.get_queryset`
    (`retrieve`/`retire`/`attachments`) and `AssetResolveView` (T4.1) so the
    two never drift on which relations are pre-fetched.
    """
    return Asset.objects.select_related(
        "category", "project", "location", "current_workload_user"
    ).prefetch_related(
        Prefetch("field_values", queryset=AssetFieldValue.objects.select_related("field_def")),
        "attachments",
        "tag_links__tag",
    )


class AssetViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = AssetSerializer
    permission_classes = [AssetPermission]
    # No PUT (full replace) or DELETE — contract is GET/PATCH + `retire`
    # (docs/api-and-ui.md); rows are never hard-deleted (docs/data-model.md §4).
    http_method_names = ["get", "post", "patch", "head", "options"]
    filter_backends = [DjangoFilterBackend, AssetSearchFilter, OrderingFilter]
    filterset_class = AssetFilterSet
    ordering_fields = ["name", "created_at", "status", "purchase_date"]
    # Deliberately NO class-level `ordering = [...]` (code-review finding,
    # T1.4 follow-up: relevance ranking was dead code). DRF's `OrderingFilter`
    # runs AFTER `AssetSearchFilter` in `filter_backends`, and — regardless of
    # whether the request has a `?search=` term — `get_default_ordering()`
    # falls back to this class attribute and UNCONDITIONALLY calls
    # `.order_by(*ordering)` whenever it's non-empty, even with no `?ordering=`
    # param on the request. That silently clobbered (replaced, not appended
    # to) `AssetSearchFilter`'s own `.order_by("-rank", "-created_at")` on
    # every plain `?search=` request, so relevance ranking NEVER actually took
    # effect. With this attribute absent, `OrderingFilter.get_default_ordering`
    # returns `None` and `filter_queryset` is a no-op when the client passes
    # no `?ordering=` — letting `AssetSearchFilter`'s rank ordering (search
    # present) or `get_queryset()`'s own explicit `-created_at` (no search)
    # stand. An explicit `?ordering=...` from the client still always wins
    # (whitelisted via `ordering_fields`, applied by `OrderingFilter` last).
    # `docs/data-model.md`'s stable non-search default is instead guaranteed
    # explicitly in `get_queryset()` below, not implicitly via this attribute.
    # `?page`/`?page_size` (bounded, see `apps.common.pagination`) is the
    # default; `?cursor=...` opts into the cursor-pagination mode
    # (docs/api-and-ui.md's "cursor option for large sets") — see `paginator`
    # below, which switches per-request.
    pagination_class = BoundedPageNumberPagination

    @property
    def paginator(self) -> AssetCursorPagination | BoundedPageNumberPagination:
        # Overrides `GenericAPIView.paginator`'s cached-property lookup of
        # the class-level `pagination_class` so the SAME endpoint can serve
        # either pagination style per-request: a client that already knows it
        # wants seek/cursor pagination (large sets, stable ordering, no
        # `OFFSET` cost) opts in with `?cursor=`; everyone else gets the
        # default bounded `?page`/`?page_size`.
        if not hasattr(self, "_paginator"):
            query_params = getattr(self.request, "query_params", {})
            paginator: AssetCursorPagination | BoundedPageNumberPagination
            if "cursor" in query_params:
                paginator = AssetCursorPagination()
            else:
                paginator = BoundedPageNumberPagination()
            self._paginator = paginator
        return self._paginator

    def get_queryset(self):
        # Tenant-scoped manager, resolved per-request (see module docstring).
        # `.order_by("-created_at")` here (not a class-level `ordering`
        # attribute — see that attribute's removal note above) is the stable
        # default for a non-search list with no explicit `?ordering=`:
        # `AssetSearchFilter` only overrides it (`-rank, -created_at`) when a
        # `?search=` term is present and no `?ordering=` was given;
        # `OrderingFilter` overrides it whenever `?ordering=` IS given; absent
        # both, this order stands untouched all the way to the response.
        if self.action == "list":
            # Retired-hiding + RBAC row-scope (docs/rbac.md §1, T1.4) — see
            # `visible_assets_queryset`'s own docstring; `retrieve`/`retire`/
            # `attachments` (detail routes) are NEVER filtered this way, so a
            # retired asset stays fetchable by id regardless.
            return visible_assets_queryset(self.request, ASSET_VIEW)
        # `.order_by("-created_at")` here (not a class-level `ordering`
        # attribute — see that attribute's removal note above) is the stable
        # default for a non-search list with no explicit `?ordering=`:
        # `AssetSearchFilter` only overrides it (`-rank, -created_at`) when a
        # `?search=` term is present and no `?ordering=` was given;
        # `OrderingFilter` overrides it whenever `?ordering=` IS given; absent
        # both, this order stands untouched all the way to the response.
        return _asset_detail_queryset().order_by("-created_at")

    def perform_create(self, serializer):
        asset = serializer.save()
        write_audit_log(
            tenant_id=asset.tenant_id,
            actor=self.request.user,
            action=ASSET_CREATE,
            entity_type="asset",
            entity_id=asset.id,
            before=None,
            after=asset_tracking_snapshot(asset),
            ip=client_ip(self.request),
        )

    def perform_update(self, serializer):
        # Only unit-tracking edits are audited here (an asset's count is
        # inventory-of-record); ordinary field edits stay unaudited as before.
        asset = serializer.save()
        # `before` is captured by `AssetSerializer.update` from the row it
        # locked, so it reflects the state actually overwritten.
        before = serializer.tracking_before
        after = asset_tracking_snapshot(asset)
        if before != after:
            write_audit_log(
                tenant_id=asset.tenant_id,
                actor=self.request.user,
                action=ASSET_EDIT,
                entity_type="asset",
                entity_id=asset.id,
                before=before,
                after=after,
                ip=client_ip(self.request),
            )

    @action(detail=True, methods=["post"])
    def retire(self, request, pk=None):
        asset = self.get_object()  # tenant + object-level RBAC (ASSET_RETIRE) already enforced

        if asset.status == Asset.Status.RETIRED:
            # Idempotent (docs/api-and-ui.md §1: "writes are idempotent where
            # sensible") — re-retiring an already-retired asset is a no-op,
            # not an error, and does not write a duplicate audit entry.
            return Response(self.get_serializer(asset).data, status=status.HTTP_200_OK)

        before = {"status": asset.status, "retired_at": None}
        asset.status = Asset.Status.RETIRED
        asset.retired_at = timezone.now()
        asset.save(update_fields=["status", "retired_at", "updated_at"])
        after = {"status": asset.status, "retired_at": asset.retired_at.isoformat()}

        write_audit_log(
            tenant_id=asset.tenant_id,
            actor=request.user,
            action=ASSET_RETIRE,
            entity_type="asset",
            entity_id=asset.id,
            before=before,
            after=after,
            ip=client_ip(request),
        )
        # T5.5: retiring removes the asset from the default totals/
        # per-project tiles -- invalidate immediately (see
        # `apps.dashboard.cache` module docstring).
        invalidate_tenant_dashboard(asset.tenant_id)

        return Response(self.get_serializer(asset).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get", "post"], url_path="usages")
    def usages(self, request, pk=None):
        """`GET/POST /api/v1/assets/{id}/usages` — which projects USE this
        asset, as opposed to the one that funded it (M8 §1.6).

        `GET` is `asset.view`, `POST` is `asset.edit`, both scoped to the
        asset's own funding project by
        `apps.assets.permissions._usages_permission_key` +
        `AssetPermission.has_object_permission` (via `get_object()` below).

        **This endpoint moves no money and must never be made to.** It records
        an operational fact; project spend stays `sum(Expense.amount)` for the
        project. `apps.projects.tests.test_asset_usage_moves_no_money` asserts
        that a POST here leaves every budget rollup byte-identical.

        `asset` and `tenant` are set server-side from the resolved asset —
        never from the body (R4) — and `project` is re-scoped through the
        tenant-scoped queryset in `AssetProjectUsageSerializer.get_fields`.
        """
        asset = self.get_object()

        if request.method.upper() == "POST":
            serializer = AssetProjectUsageSerializer(
                data=request.data, context={"request": request}
            )
            serializer.is_valid(raise_exception=True)
            try:
                usage = serializer.save(
                    tenant=request.user.tenant, asset=asset, created_by=request.user
                )
            except IntegrityError:
                # The partial unique index (`uniq_open_asset_project_usage`):
                # this asset already has an OPEN-ENDED usage row for that
                # project. Surface it as a 409 rather than a 500 — the client
                # should close the existing period, not create a second one.
                return problem_response(
                    status_code=status.HTTP_409_CONFLICT,
                    title="Already in use by this project",
                    detail=(
                        "This asset already has an ongoing usage record for that "
                        "project. Set an end date on the existing record first."
                    ),
                )
            write_audit_log(
                tenant_id=asset.tenant_id,
                actor=request.user,
                action=ASSET_EDIT,
                entity_type="asset_project_usage",
                entity_id=usage.id,
                before=None,
                after=AssetProjectUsageSerializer(usage).data,
                ip=client_ip(request),
            )
            return Response(AssetProjectUsageSerializer(usage).data, status=status.HTTP_201_CREATED)

        queryset = AssetProjectUsage.objects.filter(asset=asset).select_related(
            "project", "created_by"
        )
        page = self.paginate_queryset(queryset)
        serializer = AssetProjectUsageSerializer(page if page is not None else queryset, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="expense-prefill")
    def expense_prefill(self, request, pk=None):
        """`GET /api/v1/assets/{id}/expense-prefill` — the asset's own
        purchase facts, shaped as an `Expense` draft so the project expense
        form can offer "fetch from this asset" instead of making someone
        re-key what the asset record already holds.

        Pure convenience and pure READ: every field here is one the caller can
        already see on `GET /assets/{id}` (hence plain `asset.view`,
        `ACTION_PERMISSION_MAP["expense_prefill"]`), just relabeled into
        expense vocabulary — `purchase_cost` -> `amount`, `supplier` ->
        `vendor`, `purchase_date` -> `date`. It creates nothing; the client
        still submits a normal `POST /projects/{id}/expenses`, and the user
        stays free to edit or ignore every value.

        `documents` lists the asset's `doc`-kind attachments (a PO/invoice
        scan filed against the asset) as CANDIDATES — copying one onto the
        expense is a separate, explicitly-authorized write
        (`POST /expenses/{id}/attachment-from-asset`, `expense.manage`), never
        a side effect of reading this.
        """
        asset = self.get_object()  # tenant + object-level RBAC already enforced

        # EVERY attachment is a candidate, not just `kind="doc"`. Filtering on
        # `kind` was a real bug: the most common way an invoice reaches an
        # asset is a phone photo of the paper one, which is `kind="photo"` and
        # was therefore silently invisible here — "fetch the invoice" returned
        # an empty list for exactly the case it exists to serve.
        #
        # Ordering is the useful part: financial documents first (invoice ->
        # receipt -> PO -> quote, `Attachment.FINANCIAL_DOC_TYPES`), then
        # anything else, newest first within each band. The client can then
        # preselect `documents[0]` and be right almost always, without
        # re-deriving this ranking.
        rank = {doc_type: i for i, doc_type in enumerate(Attachment.FINANCIAL_DOC_TYPES)}
        ordered = sorted(
            asset.attachments.all(),
            key=lambda a: (rank.get(a.doc_type, len(rank)), -a.created_at.timestamp()),
        )
        documents = [
            {
                "id": attachment.id,
                "filename": attachment.filename,
                "content_type": attachment.content_type,
                "size": attachment.size,
                "kind": attachment.kind,
                "doc_type": attachment.doc_type,
                "is_financial": attachment.doc_type in Attachment.FINANCIAL_DOC_TYPES,
                "created_at": attachment.created_at,
            }
            for attachment in ordered
        ]
        return Response(
            {
                "asset": asset.id,
                "asset_name": asset.name,
                "project": asset.project_id,
                # `str`, not the raw `Decimal`: DRF's JSON renderer would
                # emit a float and silently cost cents on a large amount.
                # Matches how `ExpenseSerializer` renders `amount`.
                "amount": str(asset.purchase_cost) if asset.purchase_cost is not None else None,
                "currency": asset.currency,
                "date": asset.purchase_date,
                "vendor": asset.supplier,
                "description": asset.name,
                "url": asset.url,
                "documents": documents,
            }
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="attachments",
        parser_classes=[MultiPartParser, FormParser],
    )
    def attachments(self, request, pk=None):
        asset = self.get_object()  # tenant + object-level RBAC (ASSET_ATTACH) already enforced

        uploaded_file = request.FILES.get("file")
        if uploaded_file is None:
            return problem_response(
                status_code=status.HTTP_400_BAD_REQUEST,
                title="Missing file",
                detail="A multipart 'file' field is required.",
            )

        kind = request.data.get("kind", "photo")
        if kind not in ("photo", "doc"):
            return problem_response(
                status_code=status.HTTP_400_BAD_REQUEST,
                title="Invalid kind",
                detail="'kind' must be 'photo' or 'doc'.",
            )

        # `doc_type` is the SEMANTIC label (invoice/PO/receipt/...), separate
        # from `kind`'s storage/content-type role — a phone photo of a paper
        # invoice is `kind="photo"`, `doc_type="invoice"`. Optional: an
        # untagged upload stays `""` and is still offered (ranked lower) by
        # the expense prefill.
        doc_type = request.data.get("doc_type", "") or ""
        valid_doc_types = {choice[0] for choice in Attachment.DocType.choices}
        if doc_type not in valid_doc_types:
            return problem_response(
                status_code=status.HTTP_400_BAD_REQUEST,
                title="Invalid doc_type",
                detail=f"'doc_type' must be one of {sorted(valid_doc_types - {''})}, or omitted.",
            )

        # Size cap + content-type/extension allowlist (code-review hardening
        # finding) — validated BEFORE any bytes are written to the storage
        # backend. `validate_attachment_upload` raises `serializers.
        # ValidationError` on rejection, which DRF's own exception handling
        # (`apps.common.errors.rfc7807_exception_handler`) turns into a
        # clean 400 problem+json response, same as every other validation
        # error in this app.
        validate_attachment_upload(kind=kind, uploaded_file=uploaded_file)

        # Bytes go to the storage backend (volume via django-storages); only
        # the returned key + metadata is ever persisted below.
        storage_key, content_type, size = save_attachment_file(
            tenant_id=asset.tenant_id, anchor_id=asset.id, uploaded_file=uploaded_file
        )
        attachment = Attachment.objects.create(
            tenant=asset.tenant,
            asset=asset,
            kind=kind,
            doc_type=doc_type,
            storage_key=storage_key,
            filename=uploaded_file.name,
            content_type=content_type,
            size=size,
            uploaded_by=request.user,
        )
        return Response(AttachmentSerializer(attachment).data, status=status.HTTP_201_CREATED)


class AssetResolveView(generics.RetrieveAPIView):
    """T4.1 — `GET /api/v1/resolve/{qr_token}`: the scan/label target.

    `qr_token` is the stable, unguessable per-asset token
    (`Asset.qr_token`, `uniq_asset_tenant_qr_token`), so this is a plain
    unique-field lookup — no ambiguity, no ordering/pagination concerns.

    Tenant isolation + RBAC (golden-path steps 2-3): `get_queryset()` is
    `_asset_detail_queryset()`, the SAME tenant-scoped (`Asset.objects`,
    never `all_objects`/a raw query) base queryset `AssetViewSet` uses for
    `retrieve` — a token belonging to another tenant simply matches no row
    under the current tenant's connection-level scope, so it 404s exactly
    like an unknown token does; the response never distinguishes "doesn't
    exist" from "exists in a tenant you can't see" (R4: no existence leak).
    `permission_classes`/`action = "retrieve"` reuse `AssetPermission`
    UNCHANGED: `has_permission()` gates on "holds `asset.view` somewhere",
    then `has_object_permission()` (auto-invoked by `get_object()` below)
    makes the real scope-correct call against the resolved asset's actual
    project — identical rule to `GET /api/v1/assets/{id}/`.

    No audit entry: this is a pure read, not in `docs/rbac.md` §5's
    mandatory-audit action list.
    """

    serializer_class = AssetSerializer
    permission_classes = [AssetPermission]
    lookup_field = "qr_token"
    lookup_url_kwarg = "qr_token"
    action = "retrieve"  # AssetPermission keys off `view.action`, same as the viewset.

    def get_queryset(self):
        return _asset_detail_queryset()


class AssetAttachmentViewSet(mixins.DestroyModelMixin, viewsets.GenericViewSet):
    """`DELETE /api/v1/attachments/{id}` — remove a photo/PO/receipt from an
    asset. Upload lives on the asset itself (`POST /assets/{id}/attachments`,
    `AssetViewSet.attachments`); this is the missing other half of that pair.
    Mirrors `apps.projects.api.ExpenseAttachmentViewSet` exactly, including
    its reclaim-the-disk-space behavior.

    Tenant scoping: `Attachment.objects` (the tenant-scoped, fail-closed
    manager) resolved per request — an id from another tenant simply 404s.

    RBAC: `apps.assets.permissions.AssetAttachmentPermission` — `asset.attach`
    scoped to the OWNING ASSET's project (deleting a file is the same
    authorization intent as attaching one).
    """

    serializer_class = AttachmentSerializer
    permission_classes = [AssetAttachmentPermission]
    http_method_names = ["delete", "head", "options"]

    def get_queryset(self):
        return Attachment.objects.select_related("asset", "uploaded_by")

    def perform_destroy(self, instance: Attachment):
        before = AttachmentSerializer(instance).data
        tenant_id = instance.tenant_id
        attachment_id = instance.id
        asset_id = instance.asset_id
        storage_key = instance.storage_key
        instance.delete()

        # Delete the actual file too, not just the DB row: an orphaned blob
        # would keep consuming the NAS volume forever with nothing left
        # pointing at it. `save_attachment_file` writes via
        # `default_storage.save(...)`, so `default_storage.delete()` is the
        # symmetric call — correct for the local volume or an S3-compatible
        # backend alike, never a hardcoded path join. Best-effort by design:
        # the DB delete is already committed, so a missing file or a backend
        # hiccup must not roll it back (same posture, and the same reasoning,
        # as `apps.projects.api.ExpenseAttachmentViewSet.perform_destroy`).
        try:
            default_storage.delete(storage_key)
        except Exception:
            logger.warning(
                "Failed to delete storage object %r for attachment %s (asset %s, "
                "tenant %s) after DB row delete; DB delete already committed.",
                storage_key,
                attachment_id,
                asset_id,
                tenant_id,
                exc_info=True,
            )

        write_audit_log(
            tenant_id=tenant_id,
            actor=self.request.user,
            action=ASSET_ATTACH,
            entity_type="attachment",
            entity_id=attachment_id,
            before=before,
            after=None,
            ip=client_ip(self.request),
        )


class AssetProjectUsageViewSet(
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """`PATCH/DELETE /api/v1/asset-usages/{id}` — close out or remove a
    "project X uses this asset" record (M8 Phase 1).

    No `list`/`create` at this top level: both live nested under
    `/assets/{id}/usages` (`AssetViewSet.usages`), so a client can never
    enumerate or create usage rows without an asset context — the same shape
    `apps.projects.api.ExpenseViewSet` uses for expenses under a project.

    The common operation here is a PATCH setting `end_date` ("we gave the drone
    back"), which is what frees the partial unique index to allow a later
    period for the same pair.

    Tenant scoping: `AssetProjectUsage.objects` (the fail-closed tenant-scoped
    manager) resolved per request — an id from another tenant simply 404s.
    RBAC: `AssetProjectUsagePermission`, scoped to the owning asset's funding
    project.
    """

    serializer_class = AssetProjectUsageSerializer
    permission_classes = [AssetProjectUsagePermission]
    http_method_names = ["patch", "delete", "head", "options"]

    def get_queryset(self):
        return AssetProjectUsage.objects.select_related("asset", "project", "created_by")

    def perform_update(self, serializer):
        usage = serializer.instance
        before = AssetProjectUsageSerializer(usage).data
        serializer.save()
        write_audit_log(
            tenant_id=usage.tenant_id,
            actor=self.request.user,
            action=ASSET_EDIT,
            entity_type="asset_project_usage",
            entity_id=usage.id,
            before=before,
            after=AssetProjectUsageSerializer(serializer.instance).data,
            ip=client_ip(self.request),
        )

    def perform_destroy(self, instance):
        before = AssetProjectUsageSerializer(instance).data
        tenant_id = instance.tenant_id
        usage_id = instance.id
        instance.delete()
        write_audit_log(
            tenant_id=tenant_id,
            actor=self.request.user,
            action=ASSET_EDIT,
            entity_type="asset_project_usage",
            entity_id=usage_id,
            before=before,
            after=None,
            ip=client_ip(self.request),
        )
