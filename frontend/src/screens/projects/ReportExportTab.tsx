import { useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Group,
  Loader,
  SimpleGrid,
  Stack,
  Text,
  Title,
} from "@mantine/core";
import { api } from "../../api/client";
import { useProjectArchiveJob } from "./useProjectArchiveJob";
import { useProjectReportJob } from "./useProjectReportJob";

const CSV_FIELDS: { value: string; label: string }[] = [
  { value: "date", label: "Date" },
  { value: "category", label: "Category" },
  { value: "vendor", label: "Vendor" },
  { value: "invoice_number", label: "Invoice #" },
  { value: "amount", label: "Amount" },
  { value: "currency", label: "Currency" },
  { value: "description", label: "Description" },
  { value: "asset", label: "Asset" },
];

/** "today 14:02" / "Dec 12, 14:02" — when a ready file was prepared. */
function preparedAt(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  const time = date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? `today ${time}`
    : `${date.toLocaleDateString([], { month: "short", day: "numeric" })}, ${time}`;
}

interface ReportExportTabProps {
  projectId: number;
}

/**
 * Project hub — Report tab (`docs/tasks/M7-project-grants.md`: "one click
 * produces a structured PDF report and a field-selectable spreadsheet").
 *
 * **Report PDF**: `POST /projects/{id}/report` -> poll `GET /jobs/{id}` ->
 * download, reusing the EXACT same async-job poller pattern the Labels
 * screen established for label-sheet PDFs (`useProjectReportJob` mirrors
 * `useLabelJob`; the polling/status-rendering JSX below mirrors
 * `LabelsScreen`'s own).
 *
 * **Export CSV**: a field-selection checklist -> a plain `<a>` navigation to
 * `GET /projects/{id}/export.csv?fields=...` (same "browser navigation,
 * session cookie rides along" pattern as the Asset List's own CSV export —
 * `api.exportProjectCsvUrl` builds the URL, never fetches the body itself).
 *
 * Both actions require `expense.view` scoped to this project server-side
 * (the report/export inline the same redacted financial figures as the
 * Overview tab) — a caller without it gets a 403 on `POST report`,
 * surfaced via `useProjectReportJob`'s `error` state, same "403 is a normal
 * handled outcome" posture as everywhere else in this app.
 */
export function ReportExportTab({ projectId }: ReportExportTabProps) {
  const { job, submitting, error, generate, reset, adopt } = useProjectReportJob();
  const {
    job: archiveJob,
    submitting: archiveSubmitting,
    error: archiveError,
    generate: generateArchive,
    reset: resetArchive,
    adopt: adoptArchive,
  } = useProjectArchiveJob();

  // Both jobs keep running in the background if the user leaves this tab;
  // pick up the latest of each on return instead of showing a blank form
  // (and making them prepare the same ZIP again). Best-effort: if the lookup
  // fails the tab simply starts fresh, exactly as before.
  useEffect(() => {
    let cancelled = false;
    api
      .getLatestProjectExports(projectId)
      .then((latest) => {
        if (cancelled) return;
        if (latest.retention_days) setRetentionDays(latest.retention_days);
        if (latest.archive) adoptArchive(latest.archive);
        if (latest.report) adopt(latest.report);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [projectId, adopt, adoptArchive]);
  const [archiveDocuments, setArchiveDocuments] = useState(true);
  const [archiveInvoices, setArchiveInvoices] = useState(true);
  const [archiveAssetAttachments, setArchiveAssetAttachments] = useState(false);
  const [archiveReport, setArchiveReport] = useState(true);
  // How long the server keeps a generated file (`GENERATED_FILE_RETENTION_DAYS`).
  const [retentionDays, setRetentionDays] = useState(7);
  const [selectedFields, setSelectedFields] = useState<string[]>(
    CSV_FIELDS.map((f) => f.value),
  );
  // Defaults ON: a report generated for an audit is expected to *contain* the
  // receipts, not merely list their filenames. Leaving this off by default was
  // reported as "the report didn't include all receipts" — technically the
  // user's choice, but not one anyone knowingly made.
  const [includeInvoiceScans, setIncludeInvoiceScans] = useState(true);
  const [includeProjectDocuments, setIncludeProjectDocuments] = useState(false);

  const isPolling =
    job !== null && (job.status === "queued" || job.status === "running");
  const isDone =
    job !== null && (job.status === "succeeded" || job.status === "failed");
  const archivePolling =
    archiveJob !== null &&
    (archiveJob.status === "queued" || archiveJob.status === "running");
  const archiveDone =
    archiveJob !== null &&
    (archiveJob.status === "succeeded" || archiveJob.status === "failed");

  const toggleField = (value: string) => {
    setSelectedFields((prev) =>
      prev.includes(value) ? prev.filter((f) => f !== value) : [...prev, value],
    );
  };

  return (
    <Stack gap="lg" data-testid="report-export-tab">
      <Card withBorder padding="md">
        <Title order={5} mb="sm">
          PDF report
        </Title>
        <Text size="sm" c="dimmed" mb="sm">
          A structured audit-ready report: grant metadata, budget vs. spend, the
          per-category breakdown, and the itemized expense ledger.
        </Text>

        {!isPolling && !isDone && (
          <>
            {error && (
              <Alert color="red" mb="sm" title="Couldn't generate the report">
                {error}
              </Alert>
            )}
            <Checkbox
              label="Include receipt & bank statement scans in the PDF"
              description="Embeds each scan directly in the report, so it stands alone as an audit document. Uncheck for a smaller PDF that lists them by filename only."
              checked={includeInvoiceScans}
              onChange={(event) =>
                setIncludeInvoiceScans(event.currentTarget.checked)
              }
              mb="sm"
              data-testid="report-include-invoice-scans-checkbox"
            />
            <Checkbox
              label="Include project documents (proposals, contracts, progress reports) in the PDF"
              description="Appends each document's full pages to the report — can make the PDF much larger."
              checked={includeProjectDocuments}
              onChange={(event) =>
                setIncludeProjectDocuments(event.currentTarget.checked)
              }
              mb="sm"
              data-testid="report-include-project-documents-checkbox"
            />
            <Button
              onClick={() =>
                void generate(projectId, {
                  includeInvoiceScans,
                  includeProjectDocuments,
                })
              }
              loading={submitting}
              data-testid="generate-report-button"
            >
              Generate report
            </Button>
          </>
        )}

        {isPolling && (
          <Group gap="sm" data-testid="report-job-polling">
            <Loader size="sm" />
            <Text c="dimmed">
              {job?.status === "running" ? "Rendering your report…" : "Queued…"}
            </Text>
            <Button
              variant="subtle"
              size="xs"
              onClick={reset}
              data-testid="report-start-over"
            >
              Start over
            </Button>
          </Group>
        )}

        {isDone && job?.status === "succeeded" && (
          <Stack gap="sm" data-testid="report-job-succeeded">
            <Text fw={600}>Your report is ready.</Text>
            <Text size="sm" c="dimmed" data-testid="report-prepared-at">
              Prepared {preparedAt(job.finished_at ?? job.created_at)}. Kept for{" "}
              {retentionDays} days; generating a new one replaces it.
            </Text>
            <Group>
              <Button
                component="a"
                href={job.download_url ?? undefined}
                download={job.result_filename || undefined}
                data-testid="report-download-link"
              >
                Download PDF
              </Button>
              <Button variant="light" onClick={reset}>
                Generate again
              </Button>
            </Group>
          </Stack>
        )}

        {isDone && job?.status === "failed" && (
          <Stack gap="sm" data-testid="report-job-failed">
            <Alert color="red" title="Report generation failed">
              {job.error || "Something went wrong while rendering the PDF."}
            </Alert>
            <Button variant="light" onClick={reset}>
              Try again
            </Button>
          </Stack>
        )}
      </Card>

      <Card withBorder padding="md">
        <Title order={5} mb="sm">
          Download all documents (ZIP)
        </Title>
        <Text size="sm" c="dimmed" mb="sm">
          The ORIGINAL files, foldered by kind, plus an{" "}
          <code>expenses.xlsx</code> spreadsheet (every order with its date,
          amount and invoice folder, and every item), the project report PDF,
          and a <code>manifest.csv</code> listing every file. This is the
          bundle to keep locally or hand to an auditor.
        </Text>

        {!archivePolling && !archiveDone && (
          <>
            {archiveError && (
              <Alert color="red" mb="sm" title="Couldn't start the download">
                {archiveError}
              </Alert>
            )}
            <Checkbox
              label="Project documents"
              description="Proposals, contracts, progress reports, other"
              checked={archiveDocuments}
              onChange={(event) =>
                setArchiveDocuments(event.currentTarget.checked)
              }
              mb="xs"
              data-testid="archive-include-documents"
            />
            <Checkbox
              label="Invoice / receipt scans"
              description="Bank statements and receipts, one folder per order"
              checked={archiveInvoices}
              onChange={(event) =>
                setArchiveInvoices(event.currentTarget.checked)
              }
              mb="xs"
              data-testid="archive-include-invoices"
            />
            <Checkbox
              label="Project report PDF"
              description="The same report as above; it lists the scans, whose originals are in the ZIP"
              checked={archiveReport}
              onChange={(event) =>
                setArchiveReport(event.currentTarget.checked)
              }
              mb="xs"
              data-testid="archive-include-report"
            />
            <Checkbox
              label="Asset attachments"
              description="Every file attached to assets on this project — can be very large, so off by default"
              checked={archiveAssetAttachments}
              onChange={(event) =>
                setArchiveAssetAttachments(event.currentTarget.checked)
              }
              mb="sm"
              data-testid="archive-include-asset-attachments"
            />
            <Button
              onClick={() =>
                void generateArchive(projectId, {
                  includeDocuments: archiveDocuments,
                  includeInvoices: archiveInvoices,
                  includeAssetAttachments: archiveAssetAttachments,
                  includeReport: archiveReport,
                })
              }
              loading={archiveSubmitting}
              disabled={
                !archiveDocuments &&
                !archiveInvoices &&
                !archiveAssetAttachments &&
                !archiveReport
              }
              data-testid="generate-archive-button"
            >
              Prepare download
            </Button>
          </>
        )}

        {archivePolling && (
          <Group gap="sm" data-testid="archive-job-polling">
            <Loader size="sm" />
            <Text c="dimmed">
              {archiveJob?.status === "running"
                ? "Collecting files…"
                : "Queued…"}
            </Text>
            <Button
              variant="subtle"
              size="xs"
              onClick={resetArchive}
              data-testid="archive-start-over"
            >
              Start over
            </Button>
          </Group>
        )}

        {archiveDone && archiveJob?.status === "succeeded" && (
          <Stack gap="sm" data-testid="archive-job-succeeded">
            <Text fw={600}>Your archive is ready.</Text>
            <Text size="sm" c="dimmed" data-testid="archive-prepared-at">
              Prepared {preparedAt(archiveJob.finished_at ?? archiveJob.created_at)}.
              Kept for {retentionDays} days; preparing a new one replaces it.
            </Text>
            <Group>
              <Button
                component="a"
                href={archiveJob.download_url ?? undefined}
                download={archiveJob.result_filename || undefined}
                data-testid="archive-download-link"
              >
                Download ZIP
              </Button>
              <Button variant="light" onClick={resetArchive}>
                Prepare a new one
              </Button>
            </Group>
          </Stack>
        )}

        {archiveDone && archiveJob?.status === "failed" && (
          <Stack gap="sm" data-testid="archive-job-failed">
            <Alert color="red" title="Couldn't build the archive">
              {archiveJob.error ||
                "Something went wrong while collecting the files."}
            </Alert>
            <Button variant="light" onClick={resetArchive}>
              Try again
            </Button>
          </Stack>
        )}
      </Card>

      <Card withBorder padding="md">
        <Title order={5} mb="sm">
          Export CSV
        </Title>
        <Text size="sm" c="dimmed" mb="sm">
          Choose which columns to include in the expense ledger export.
        </Text>
        <SimpleGrid cols={{ base: 2, sm: 4 }} mb="sm">
          {CSV_FIELDS.map((f) => (
            <Checkbox
              key={f.value}
              label={f.label}
              checked={selectedFields.includes(f.value)}
              onChange={() => toggleField(f.value)}
            />
          ))}
        </SimpleGrid>
        <Button
          component="a"
          href={api.exportProjectCsvUrl(projectId, selectedFields)}
          variant="light"
          disabled={selectedFields.length === 0}
          data-testid="export-project-csv-button"
        >
          Export CSV
        </Button>
      </Card>
    </Stack>
  );
}
