"""Project document/attachment ZIP bundle — "give me everything on file for
this project so I can hand it to an auditor / keep a local copy".

Distinct from `apps.projects.report`, deliberately: the report RENDERS a PDF
(and can *rasterize* scans into it, losing fidelity and filenames); this
module ships the **original files, byte-for-byte**, in a structured tree with
a manifest, which is what an audit actually wants.

Layout inside the archive (`_archive_root` is `<code or slug of name>`):

    <root>/
      README.txt                  — what this bundle is, when/who generated it
      manifest.csv                — one row per file: path, source, size, uploader, uploaded_at
      expenses.xlsx               — spreadsheet: Summary, Orders (one row per bank
                                    charge, as the Expenses tab lists them) and Items
      expenses.csv                — the item-level ledger (same columns as the CSV export)
      <root>-report.pdf           — (default on) the rendered project report PDF
      documents/<kind>/<file>     — ProjectDocument originals, foldered by kind
      invoices/order-NNN-…/<file> — every order's paperwork: bank statement
                                    (PaymentAttachment), receipt scans
                                    (PurchaseAttachment) and any pre-M8
                                    ExpenseAttachment on its items
      invoices/unreconciled-receipts/…, invoices/unlinked-expenses/…
                                  — paperwork not (yet) tied to a bank charge
      assets/<asset>/<file>       — (opt-in) attachments of assets assigned to the project

**Where invoices live (the bug this layout fixes).** Since M8 an order's
paperwork hangs off `finance.Payment` (bank statement) and `finance.Purchase`
(receipt scan) — NOT off the individual `Expense` lines. Reading only
`ExpenseAttachment` (as this module originally did) produced an archive with a
handful of pre-M8 invoices and none of the real ones. The order numbering here
is `apps.projects.services._report_orders`'s, so "Order 7" in the ZIP, the
spreadsheet and the report PDF is the same charge.

**Memory posture (R2 / the DS220+'s RAM ceiling):** the ZIP is built into a
`SpooledTemporaryFile` on the worker's disk and every member file is streamed
in chunk-by-chunk from `default_storage` — the whole bundle is NEVER
materialized in RAM, which matters because a project with a few hundred
invoice scans can easily be hundreds of MB. `MAX_ARCHIVE_BYTES` is a hard cap
checked as bytes are copied: over it, the job FAILS with a clear, actionable
message rather than OOM-ing the worker (and taking Celery down with it).

Storage keys that are missing/unreadable are recorded in the manifest with a
`MISSING` status and skipped, never fatal: a bundle that is complete except
for one lost file is far more useful to an auditor than no bundle at all.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from datetime import timezone as dt_timezone
from tempfile import SpooledTemporaryFile
from typing import Any, Iterator

from django.core.files.storage import default_storage

from apps.assets.models import Asset, Attachment

from .models import Expense, ExpenseAttachment, Project, ProjectDocument

logger = logging.getLogger(__name__)

# Hard ceiling on total UNCOMPRESSED bytes copied into one archive. 512 MiB is
# comfortably above any realistic single-project document set for this lab
# while staying well under the NAS's per-container memory/disk headroom
# (`docs/deployment.md` mem_limits) — and, critically, it is enforced while
# streaming, so hitting it costs a failed job, not a killed worker.
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024

# `SpooledTemporaryFile` keeps the archive in RAM up to this size and
# transparently rolls over to a real temp file beyond it — small bundles never
# touch disk, large ones never blow up memory.
SPOOL_MAX_BYTES = 8 * 1024 * 1024

COPY_CHUNK_BYTES = 256 * 1024

_UNSAFE_PATH_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


class ArchiveTooLarge(Exception):
    """Raised when the streamed byte count crosses `MAX_ARCHIVE_BYTES`."""


def _safe_component(value: str, *, fallback: str = "unnamed", max_length: int = 60) -> str:
    """One path component, sanitized for a ZIP entry name.

    Not cosmetic: a `filename` is user-supplied (upload metadata), so it is
    exactly the input a Zip-Slip payload (`../../etc/…`) would arrive on. By
    collapsing everything outside `[A-Za-z0-9._-]` and stripping leading dots,
    no member path can escape its folder when the auditor extracts the bundle.
    """
    cleaned = _UNSAFE_PATH_CHARS.sub("-", (value or "").strip()).strip("-._")
    cleaned = cleaned[:max_length].strip("-._")
    return cleaned or fallback


def _archive_root(project: Project) -> str:
    base = project.code or project.name
    return _safe_component(base, fallback=f"project-{project.id}")


@dataclass
class ManifestRow:
    path: str
    source: str
    filename: str
    size: int
    uploaded_by: str
    uploaded_at: str
    status: str = "OK"


@dataclass
class ArchiveStats:
    file_count: int = 0
    total_bytes: int = 0
    missing_count: int = 0
    rows: list[ManifestRow] = field(default_factory=list)
    # Folder (relative to the archive root) each order's paperwork landed in,
    # keyed by `Payment.id` — the spreadsheet's Orders sheet points at it.
    order_folders: dict[int, str] = field(default_factory=dict)
    report_included: bool = False
    report_error: str = ""


def _iter_storage_chunks(storage_key: str) -> Iterator[bytes]:
    with default_storage.open(storage_key, "rb") as fh:
        while True:
            chunk = fh.read(COPY_CHUNK_BYTES)
            if not chunk:
                return
            yield chunk


def _add_file(
    zf: zipfile.ZipFile,
    stats: ArchiveStats,
    *,
    arcname: str,
    storage_key: str,
    source: str,
    filename: str,
    declared_size: int,
    uploaded_by: str,
    uploaded_at: Any,
) -> None:
    """Stream one stored file into the archive, or record it as MISSING."""
    uploaded_at_str = uploaded_at.isoformat() if uploaded_at else ""
    try:
        written = 0
        with zf.open(arcname, "w") as dest:
            for chunk in _iter_storage_chunks(storage_key):
                stats.total_bytes += len(chunk)
                if stats.total_bytes > MAX_ARCHIVE_BYTES:
                    raise ArchiveTooLarge(arcname)
                written += len(chunk)
                dest.write(chunk)
    except ArchiveTooLarge:
        raise
    except Exception:
        # Missing/unreadable storage object (deleted volume file, backend
        # hiccup). Record it and keep going — see module docstring.
        stats.missing_count += 1
        stats.rows.append(
            ManifestRow(
                path=arcname,
                source=source,
                filename=filename,
                size=declared_size,
                uploaded_by=uploaded_by,
                uploaded_at=uploaded_at_str,
                status="MISSING",
            )
        )
        return

    stats.file_count += 1
    stats.rows.append(
        ManifestRow(
            path=arcname,
            source=source,
            filename=filename,
            size=written,
            uploaded_by=uploaded_by,
            uploaded_at=uploaded_at_str,
        )
    )


def _user_label(user) -> str:
    return getattr(user, "email", "") or ""


def _expenses_csv(project: Project) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "expense_id",
            "date",
            "amount",
            "currency",
            "category",
            "vendor",
            "invoice_number",
            "description",
            "asset",
            "created_by",
            "created_at",
        ]
    )
    expenses = (
        Expense.objects.filter(project=project)
        .select_related("category", "asset", "created_by")
        .order_by("date", "id")
    )
    for expense in expenses:
        writer.writerow(
            [
                expense.id,
                expense.date.isoformat() if expense.date else "",
                expense.amount,
                expense.currency or project.currency or "",
                expense.category.name if expense.category else "",
                expense.vendor,
                expense.invoice_number,
                expense.description,
                expense.asset.name if expense.asset else "",
                _user_label(expense.created_by),
                expense.created_at.isoformat() if expense.created_at else "",
            ]
        )
    return buffer.getvalue()


def _add_invoices(
    zf: zipfile.ZipFile,
    stats: ArchiveStats,
    *,
    project: Project,
    root: str,
    orders: list,
) -> None:
    """Every piece of financial paperwork on the project, foldered by ORDER.

    Three sources, mirroring `resolve_project_report_data`'s appendix (the two
    must never disagree about what is on file):

    1. `PaymentAttachment` — the bank statement, on the order itself;
    2. `PurchaseAttachment` — each receipt scan, on its `Purchase`, which may
       be linked to an order or still unreconciled (`payment=NULL`);
    3. `ExpenseAttachment` — pre-M8 scans held by an item. Filed with the
       item's order/receipt when it has one, so paperwork lands next to the
       charge it supports regardless of which table stores it.
    """
    from apps.finance.models import Purchase

    def _add(folder: str, prefix: str, attachment, source: str) -> None:
        name = _safe_component(attachment.filename, fallback=f"file-{attachment.id}")
        _add_file(
            zf,
            stats,
            arcname=f"{root}/invoices/{folder}/{prefix}{attachment.id}-{name}",
            storage_key=attachment.storage_key,
            source=f"{source}:{attachment.id}",
            filename=attachment.filename,
            declared_size=attachment.size,
            uploaded_by=_user_label(attachment.uploaded_by),
            uploaded_at=attachment.created_at,
        )

    purchase_folder: dict[int, tuple[str, str]] = {}

    for number, order in enumerate(orders, start=1):
        paid_on = order.paid_on.isoformat() if order.paid_on else "undated"
        vendor = _safe_component(order.vendor, fallback="vendor", max_length=40)
        folder = f"order-{number:03d}-{paid_on}-{vendor}"
        before = len(stats.rows)
        for attachment in order.attachments.all():
            _add(folder, "statement-", attachment, "payment_attachment")
        purchases = list(order.purchases.all())
        for index, purchase in enumerate(purchases, start=1):
            prefix = f"receipt-{index}-" if len(purchases) > 1 else "receipt-"
            purchase_folder[purchase.id] = (folder, prefix)
            for attachment in purchase.attachments.all():
                _add(folder, prefix, attachment, "purchase_attachment")
        if len(stats.rows) > before:
            # Only point the spreadsheet at a folder that actually exists in
            # the ZIP (an archive holds no empty directories).
            stats.order_folders[order.id] = f"invoices/{folder}"

    # Receipts recorded against this project's items but not yet matched to a
    # bank charge — real paperwork, just not reconciled yet.
    unreconciled = (
        Purchase.objects.filter(payment__isnull=True, expenses__project=project)
        .distinct()
        .prefetch_related("attachments__uploaded_by")
        .order_by("date", "id")
    )
    for purchase in unreconciled:
        label = purchase.receipt_number or purchase.vendor_order_number or purchase.vendor
        folder = (
            f"unreconciled-receipts/{purchase.id:06d}-"
            f"{_safe_component(label, fallback='receipt', max_length=40)}"
        )
        purchase_folder[purchase.id] = (folder, "receipt-")
        for attachment in purchase.attachments.all():
            _add(folder, "receipt-", attachment, "purchase_attachment")

    legacy = (
        ExpenseAttachment.objects.filter(expense__project=project)
        .select_related("expense__purchase", "uploaded_by")
        .order_by("expense_id", "id")
    )
    for attachment in legacy:
        expense = attachment.expense
        if expense.purchase_id in purchase_folder:
            folder, _ = purchase_folder[expense.purchase_id]
            prefix = f"item-{expense.id}-"
            if expense.purchase.payment_id and expense.purchase.payment_id not in (
                stats.order_folders
            ):
                stats.order_folders[expense.purchase.payment_id] = f"invoices/{folder}"
        else:
            label = expense.invoice_number or expense.vendor or f"expense-{expense.id}"
            folder = (
                f"unlinked-expenses/{expense.id:06d}-{_safe_component(label, fallback='expense')}"
            )
            prefix = ""
        _add(folder, prefix, attachment, "expense_attachment")


def _render_report(project: Project, stats: ArchiveStats) -> bytes | None:
    """The project report PDF, for the bundle. Best-effort: a rendering failure
    is noted in README.txt rather than costing the user the whole archive.

    Rendered WITHOUT embedded scans, deliberately: every scan is already in
    the ZIP byte-for-byte under `invoices/` (the report still lists each one
    by filename), and embedding them is the most memory-hungry render in the
    system — up to ~200 MB of scan bytes resident at once on a worker capped
    at 768 MB, where an OOM kill bypasses every `except` and strands the job
    RUNNING. A standalone report with scans is still one click away on the
    Report tab, in its own job.
    """
    from .report import render_project_report_pdf
    from .services import resolve_project_report_data

    try:
        data = resolve_project_report_data(project, include_invoice_scans=False)
        pdf = render_project_report_pdf(data)
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.exception("project archive: report rendering failed for project %s", project.id)
        stats.report_error = str(exc)[:300] or exc.__class__.__name__
        return None
    stats.report_included = True
    return pdf


def _xlsx_value(value: Any) -> Any:
    """Make one cell value safe for openpyxl and for whoever opens the file.

    Control characters (common in text pasted from PDFs) make openpyxl raise
    `IllegalCharacterError`, which would fail the whole archive job over one
    description; they are stripped.
    """
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    if isinstance(value, str):
        return ILLEGAL_CHARACTERS_RE.sub("", value)
    return value


def _xlsx_append(ws, values: list[Any]) -> None:
    """`ws.append` for user-supplied data. openpyxl turns ANY string starting
    with `=` into a formula — a vendor named `=HYPERLINK(...)` would be
    formula injection against the auditor, and `=== see notes` an invalid
    formula that makes Excel offer to "repair" the file. Every such cell is
    forced back to plain text; real formulas are written separately via
    `ws.cell(...)` and never pass through here."""
    ws.append([_xlsx_value(v) for v in values])
    for cell in ws[ws.max_row]:
        if isinstance(cell.value, str) and cell.value.startswith("="):
            cell.data_type = "s"


def _expenses_xlsx(
    project: Project, orders: list, stats: ArchiveStats, *, invoices_included: bool
) -> bytes:
    """`expenses.xlsx` — the human-readable companion to the invoice folders.

    Three sheets, each a plain table (header in row 1, one record per row, no
    merged cells) so it filters, sorts and pivots cleanly:

    - *Summary* — project facts, budget vs. spent, and spend by category.
    - *Orders* — one row per bank charge, i.e. exactly what the project's
      Expenses tab lists, with the folder its paperwork is in.
    - *Items* — every `Expense` line (what `expenses.csv` holds), each pointing
      at its order number.

    Amounts and dates are written as real numbers/dates (never strings) with
    display formats, so the sheet sums and sorts correctly in Excel/Sheets.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    from .services import budget_rollup

    currency = project.currency or ""
    money = "#,##0.00"
    date_fmt = "yyyy-mm-dd"
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    total_fill = PatternFill("solid", fgColor="DDEBF7")
    missing_font = Font(bold=True, color="C00000")
    bold = Font(bold=True)
    top_rule = Border(top=Side(style="thin", color="1F4E78"))
    wrap = Alignment(wrap_text=True, vertical="top")

    def _table(ws, columns: list[tuple[str, int, str | None]]) -> None:
        """Header row, widths, frozen header, autofilter is set by `_finish`."""
        ws.append([title for title, _, _ in columns])
        for index, (_, width, _) in enumerate(columns, start=1):
            cell = ws.cell(row=1, column=index)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            ws.column_dimensions[get_column_letter(index)].width = width
        ws.row_dimensions[1].height = 30
        ws.freeze_panes = "A2"

    top = Alignment(vertical="top")

    def _format_row(ws, columns: list[tuple[str, int, str | None]]) -> None:
        row = ws.max_row
        for index, (_, _, fmt) in enumerate(columns, start=1):
            cell = ws.cell(row=row, column=index)
            cell.alignment = wrap if fmt == "wrap" else top
            if fmt == "money":
                cell.number_format = money
            elif fmt == "date":
                cell.number_format = date_fmt

    def _finish(ws, columns, sum_columns: list[int], currencies: set[str]) -> None:
        """Autofilter over the data, then a separated totals row of formulas.

        No sum across currencies: adding USD lines to SAR lines produces a
        number that matches nothing (not "Spent", not the report), which is
        worse than no total for an auditor.
        """
        last = ws.max_row
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{max(last, 1)}"
        if last < 2:
            return
        ws.append([])
        total_row = ws.max_row + 1
        if len(currencies) > 1:
            ws.cell(
                row=total_row,
                column=1,
                value=f"Mixed currencies ({', '.join(sorted(currencies))}): no single total "
                "— see Summary for the project total",
            )
            ws.cell(row=total_row, column=1).font = bold
            return
        ws.cell(row=total_row, column=1, value="Total")
        for col in sum_columns:
            letter = get_column_letter(col)
            ws.cell(row=total_row, column=col, value=f"=SUBTOTAL(9,{letter}2:{letter}{last})")
            ws.cell(row=total_row, column=col).number_format = money
        for index in range(1, len(columns) + 1):
            cell = ws.cell(row=total_row, column=index)
            cell.font = bold
            cell.fill = total_fill
            cell.border = top_rule

    wb = Workbook()

    # --- Summary ---------------------------------------------------------
    summary = wb.active
    summary.title = "Summary"
    rollup = budget_rollup(project)
    budget = rollup["budget_total"]
    spent = rollup["spent"]
    _xlsx_append(summary, [f"{project.name} — expense summary"])
    summary["A1"].font = Font(bold=True, size=14)
    summary.append([])
    facts: list[tuple[str, Any, str | None]] = [
        ("Project code", project.code or "", None),
        ("Sponsor", project.sponsor or "", None),
        ("Status", project.get_status_display(), None),
        ("Currency", currency, None),
        ("Budget", budget, "money"),
        ("Spent", spent, "money"),
        ("Remaining", rollup["remaining"], "money"),
        ("Budget used", (spent / budget) if budget else None, "pct"),
        ("Orders (bank charges)", len(orders), None),
        (
            "Generated",
            datetime.now(tz=dt_timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            None,
        ),
    ]
    for label, value, fmt in facts:
        _xlsx_append(summary, [label, value])
        row = summary.max_row
        summary.cell(row=row, column=1).font = bold
        value_cell = summary.cell(row=row, column=2)
        value_cell.alignment = Alignment(horizontal="right")
        if fmt == "money":
            value_cell.number_format = money
        elif fmt == "pct":
            value_cell.number_format = "0.0%"
    summary.append([])
    summary.append(["Spend by category", f"Total ({currency})" if currency else "Total"])
    header_row = summary.max_row
    for col in (1, 2):
        cell = summary.cell(row=header_row, column=col)
        cell.font = header_font
        cell.fill = header_fill
    first_category_row = header_row + 1
    for row in rollup["spend_by_category"]:
        _xlsx_append(summary, [row["category"], row["total"]])
        summary.cell(row=summary.max_row, column=2).number_format = money
    if summary.max_row >= first_category_row:
        last = summary.max_row
        summary.append(["Total items"])
        summary.cell(row=summary.max_row, column=2, value=f"=SUM(B{first_category_row}:B{last})")
        for col in (1, 2):
            cell = summary.cell(row=summary.max_row, column=col)
            cell.font = bold
            cell.fill = total_fill
            cell.border = top_rule
        summary.cell(row=summary.max_row, column=2).number_format = money
    summary.append([])
    summary.append(
        [
            "Note",
            '"Spent" includes receipt shipping/tax; category totals are item '
            "amounts only. See the Orders sheet for what each bank charge took.",
        ]
    )
    summary.cell(row=summary.max_row, column=1).font = bold
    summary.cell(row=summary.max_row, column=2).alignment = wrap
    summary.column_dimensions["A"].width = 26
    summary.column_dimensions["B"].width = 60

    # --- Orders ----------------------------------------------------------
    order_columns: list[tuple[str, int, str | None]] = [
        ("Order #", 9, None),
        ("Paid on", 12, "date"),
        ("Vendor", 24, None),
        ("Amount charged", 16, "money"),
        ("Currency", 10, None),
        ("Payment method", 14, None),
        ("Account", 16, None),
        ("Statement ref", 18, None),
        ("Receipt numbers", 26, "wrap"),
        ("Vendor order numbers", 26, "wrap"),
        ("Items", 8, None),
        ("Bank statement", 14, None),
        ("Receipt scans", 13, None),
        ("Invoice folder (in this ZIP)", 46, None),
        ("Notes", 40, "wrap"),
    ]
    order_sheet = wb.create_sheet("Orders")
    _table(order_sheet, order_columns)
    order_number: dict[int, int] = {}
    for number, order in enumerate(orders, start=1):
        order_number[order.id] = number
        purchases = list(order.purchases.all())
        has_statement = bool(order.attachments.all())
        _xlsx_append(
            order_sheet,
            [
                number,
                order.paid_on,
                order.vendor,
                order.amount,
                order.currency,
                order.get_method_display(),
                order.account_label,
                order.statement_ref,
                ", ".join(p.receipt_number for p in purchases if p.receipt_number),
                ", ".join(
                    sorted({p.vendor_order_number for p in purchases if p.vendor_order_number})
                ),
                sum(len(p.expenses.all()) for p in purchases),
                "on file" if has_statement else "MISSING",
                sum(len(p.attachments.all()) for p in purchases),
                stats.order_folders.get(order.id, "") if invoices_included else "",
                order.notes,
            ],
        )
        _format_row(order_sheet, order_columns)
        if not has_statement:
            order_sheet.cell(row=order_sheet.max_row, column=12).font = missing_font
    _finish(
        order_sheet,
        order_columns,
        sum_columns=[4],
        currencies={(o.currency or currency).upper() for o in orders},
    )

    # --- Items -----------------------------------------------------------
    order_of_purchase: dict[int, Any] = {
        p.id: order for order in orders for p in order.purchases.all()
    }
    item_columns: list[tuple[str, int, str | None]] = [
        ("Order #", 9, None),
        ("Order paid on", 13, "date"),
        ("Receipt #", 20, None),
        ("Item date", 12, "date"),
        ("Category", 16, None),
        ("Vendor", 22, None),
        ("Description", 48, "wrap"),
        ("Invoice #", 20, None),
        ("Amount", 13, "money"),
        ("Currency", 10, None),
        ("Asset", 36, "wrap"),
        ("Created by", 28, None),
        ("Expense ID", 11, None),
    ]
    items = wb.create_sheet("Items")
    _table(items, item_columns)
    expenses = (
        Expense.objects.filter(project=project)
        .select_related("category", "asset", "created_by", "purchase")
        .order_by("date", "id")
    )
    item_currencies: set[str] = set()
    for expense in expenses:
        item_currencies.add((expense.currency or currency).upper())
        order = order_of_purchase.get(expense.purchase_id) if expense.purchase_id else None
        _xlsx_append(
            items,
            [
                order_number.get(order.id) if order else None,
                order.paid_on if order else None,
                expense.purchase.receipt_number if expense.purchase_id else "",
                expense.date,
                expense.category.name if expense.category else "",
                expense.vendor,
                expense.description,
                expense.invoice_number,
                expense.amount,
                expense.currency or currency,
                expense.asset.name if expense.asset else "",
                _user_label(expense.created_by),
                expense.id,
            ],
        )
        _format_row(items, item_columns)
    _finish(items, item_columns, sum_columns=[9], currencies=item_currencies)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _manifest_csv(stats: ArchiveStats) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["path", "source", "original_filename", "bytes", "uploaded_by", "uploaded_at", "status"]
    )
    for row in stats.rows:
        writer.writerow(
            [
                row.path,
                row.source,
                row.filename,
                row.size,
                row.uploaded_by,
                row.uploaded_at,
                row.status,
            ]
        )
    return buffer.getvalue()


def _readme(project: Project, stats: ArchiveStats, *, generated_by: str, options: dict) -> str:
    generated_at = datetime.now(tz=dt_timezone.utc).isoformat()
    report_note = (
        f"\nThe project report PDF could not be generated ({stats.report_error}); "
        "generate it from the project's Report tab instead.\n"
        if stats.report_error
        else ""
    )
    missing_note = (
        f"\n{stats.missing_count} file(s) could not be read from storage and are listed "
        "in manifest.csv with status=MISSING.\n"
        if stats.missing_count
        else ""
    )
    return (
        f"Cortex project archive\n"
        f"======================\n\n"
        f"Project:      {project.name}\n"
        f"Code:         {project.code or '-'}\n"
        f"Sponsor:      {project.sponsor or '-'}\n"
        f"Status:       {project.status}\n"
        f"Generated:    {generated_at}\n"
        f"Generated by: {generated_by or '-'}\n"
        f"Options:      {options}\n\n"
        f"Contents\n"
        f"--------\n"
        f"  documents/  project documents (proposal, contract, progress reports, other)\n"
        f"  invoices/   bank statements and receipt scans, one folder per order\n"
        f"              (order-NNN-<paid date>-<vendor>, numbered as in the report);\n"
        f"              unreconciled-receipts/ and unlinked-expenses/ hold paperwork\n"
        f"              not yet tied to a bank charge\n"
        f"  assets/     attachments of assets assigned to this project (if included)\n"
        f"  {_archive_root(project)}-report.pdf  the project report (if included)\n"
        f"  expenses.xlsx  spreadsheet: Summary, Orders (one row per bank charge,\n"
        f"              with its invoice folder) and Items (every line item)\n"
        f"  expenses.csv  the item-level expense ledger\n"
        f"  manifest.csv  every file in this archive, with size/uploader/timestamps\n\n"
        f"{stats.file_count} file(s), {stats.total_bytes} bytes of original content.\n"
        f"{missing_note}{report_note}"
    )


def build_project_archive(
    *,
    project: Project,
    include_documents: bool = True,
    include_invoices: bool = True,
    include_asset_attachments: bool = False,
    include_report: bool = True,
    generated_by: str = "",
) -> tuple[SpooledTemporaryFile, ArchiveStats]:
    """Build the ZIP and return `(open temp file positioned at 0, stats)`.

    Caller owns closing the returned file (`apps.projects.tasks.
    generate_project_archive_zip` does, in a `finally`). Every DB read below
    goes through the tenant-scoped managers — the caller must already be
    inside `tenant_context(...)`, same requirement as the report task.
    """
    # Lazy: `services` imports heavy report/PDF machinery this module only
    # needs inside the worker.
    from .services import _report_orders

    root = _archive_root(project)
    stats = ArchiveStats()
    # Same queryset (and so the same "Order N" numbering) as the report PDF,
    # plus the uploader for the manifest without an N+1.
    orders = list(
        _report_orders(project).prefetch_related(
            "attachments__uploaded_by", "purchases__attachments__uploaded_by"
        )
    )
    spooled: SpooledTemporaryFile = SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES)

    try:
        with zipfile.ZipFile(spooled, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # Rendered FIRST, straight after `orders` was read, so the report's
            # "Order N" and the ZIP's `order-NNN` folders come from the same
            # moment's data (an order added mid-build could otherwise shift
            # one numbering and not the other).
            if include_report:
                report_pdf = _render_report(project, stats)
                if report_pdf is not None:
                    stats.total_bytes += len(report_pdf)
                    if stats.total_bytes > MAX_ARCHIVE_BYTES:
                        raise ArchiveTooLarge("report")
                    report_name = f"{root}/{root}-report.pdf"
                    zf.writestr(report_name, report_pdf)
                    stats.rows.append(
                        ManifestRow(
                            path=report_name,
                            source="generated:project_report",
                            filename=f"{root}-report.pdf",
                            size=len(report_pdf),
                            uploaded_by=generated_by,
                            uploaded_at=datetime.now(tz=dt_timezone.utc).isoformat(),
                        )
                    )
                    del report_pdf

            if include_documents:
                documents = (
                    ProjectDocument.objects.filter(project=project)
                    .select_related("uploaded_by")
                    .order_by("kind", "id")
                )
                for index, document in enumerate(documents, start=1):
                    kind = _safe_component(document.kind, fallback="other")
                    name = _safe_component(document.filename, fallback=f"document-{document.id}")
                    arcname = f"{root}/documents/{kind}/{index:03d}-{name}"
                    _add_file(
                        zf,
                        stats,
                        arcname=arcname,
                        storage_key=document.storage_key,
                        source=f"project_document:{document.id}",
                        filename=document.filename,
                        declared_size=document.size,
                        uploaded_by=_user_label(document.uploaded_by),
                        uploaded_at=document.created_at,
                    )

            if include_invoices:
                _add_invoices(zf, stats, project=project, root=root, orders=orders)

            if include_asset_attachments:
                asset_ids = list(Asset.objects.filter(project=project).values_list("id", flat=True))
                asset_names = dict(Asset.objects.filter(id__in=asset_ids).values_list("id", "name"))
                asset_attachments = (
                    Attachment.objects.filter(asset_id__in=asset_ids)
                    .select_related("uploaded_by")
                    .order_by("asset_id", "id")
                )
                for attachment in asset_attachments:
                    asset_label = _safe_component(
                        asset_names.get(attachment.asset_id, ""),
                        fallback=f"asset-{attachment.asset_id}",
                    )
                    folder = f"{attachment.asset_id:06d}-{asset_label}"
                    name = _safe_component(
                        attachment.filename, fallback=f"attachment-{attachment.id}"
                    )
                    arcname = f"{root}/assets/{folder}/{attachment.id}-{name}"
                    _add_file(
                        zf,
                        stats,
                        arcname=arcname,
                        storage_key=attachment.storage_key,
                        source=f"asset_attachment:{attachment.id}",
                        filename=attachment.filename,
                        declared_size=attachment.size,
                        uploaded_by=_user_label(attachment.uploaded_by),
                        uploaded_at=attachment.created_at,
                    )

            # Generated text files last: `manifest.csv` can only be written
            # once every member's real (streamed) size is known.
            zf.writestr(
                f"{root}/expenses.xlsx",
                _expenses_xlsx(project, orders, stats, invoices_included=include_invoices),
            )
            zf.writestr(f"{root}/expenses.csv", _expenses_csv(project))
            zf.writestr(f"{root}/manifest.csv", _manifest_csv(stats))
            zf.writestr(
                f"{root}/README.txt",
                _readme(
                    project,
                    stats,
                    generated_by=generated_by,
                    options={
                        "documents": include_documents,
                        "invoices": include_invoices,
                        "asset_attachments": include_asset_attachments,
                        "report": include_report,
                    },
                ),
            )
    except Exception:
        spooled.close()
        raise

    spooled.seek(0)
    return spooled, stats
