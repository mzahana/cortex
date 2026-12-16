import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MantineProvider } from "@mantine/core";
import { theme } from "../../theme";
import { ReportExportTab } from "./ReportExportTab";
import { api } from "../../api/client";
import type { Job, LatestProjectExports } from "../../api/types";

vi.mock("../../api/client", async () => {
  const actual =
    await vi.importActual<typeof import("../../api/client")>(
      "../../api/client",
    );
  return {
    ...actual,
    api: {
      getLatestProjectExports: vi.fn(),
      generateProjectArchive: vi.fn(),
      generateProjectReport: vi.fn(),
      getJob: vi.fn(),
      exportProjectCsvUrl: vi.fn(() => "/export.csv"),
    },
  };
});

const mockedApi = vi.mocked(api);

function makeJob(overrides: Partial<Job>): Job {
  return {
    id: "job-1",
    job_type: "project_archive_zip",
    status: "succeeded",
    error: "",
    result_filename: "archive.zip",
    download_url: "/media/project-archives/1/job-1.zip",
    created_at: "2026-12-16T10:00:00Z",
    updated_at: "2026-12-16T10:02:00Z",
    started_at: "2026-12-16T10:00:01Z",
    finished_at: "2026-12-16T10:02:00Z",
    ...overrides,
  };
}

function renderTab() {
  return render(
    <MantineProvider theme={theme}>
      <ReportExportTab projectId={2} />
    </MantineProvider>,
  );
}

describe("ReportExportTab — resuming jobs after navigating away", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows the download for a ZIP prepared before the user left the page", async () => {
    mockedApi.getLatestProjectExports.mockResolvedValue({
      archive: makeJob({}),
      report: null,
      retention_days: 7,
    });

    renderTab();

    const link = await screen.findByTestId("archive-download-link");
    expect(link).toHaveAttribute("href", "/media/project-archives/1/job-1.zip");
    expect(screen.getByTestId("archive-prepared-at")).toHaveTextContent(
      "Kept for 7 days",
    );
    expect(mockedApi.getLatestProjectExports).toHaveBeenCalledWith(2);
    // The report card is untouched: still its starting form.
    expect(screen.getByTestId("generate-report-button")).toBeInTheDocument();
  });

  it("resumes polling a ZIP that is still being prepared", async () => {
    mockedApi.getLatestProjectExports.mockResolvedValue({
      archive: makeJob({ status: "running", download_url: null, finished_at: null }),
      report: null,
      retention_days: 7,
    });
    mockedApi.getJob.mockResolvedValue(makeJob({}));

    renderTab();

    expect(await screen.findByTestId("archive-job-polling")).toBeInTheDocument();
    expect(
      await screen.findByTestId("archive-download-link", {}, { timeout: 3000 }),
    ).toBeInTheDocument();
    expect(mockedApi.getJob).toHaveBeenCalledWith("job-1");
  });

  it("starts fresh when there is nothing to resume, or the lookup fails", async () => {
    mockedApi.getLatestProjectExports.mockRejectedValue(new Error("offline"));

    renderTab();

    await waitFor(() =>
      expect(mockedApi.getLatestProjectExports).toHaveBeenCalled(),
    );
    expect(screen.getByTestId("generate-archive-button")).toBeInTheDocument();
    expect(screen.queryByTestId("archive-download-link")).not.toBeInTheDocument();
  });

  it("a click made before the lookup returns is never overwritten by it", async () => {
    let resolveLatest: (value: LatestProjectExports) => void =
      () => undefined;
    mockedApi.getLatestProjectExports.mockReturnValue(
      new Promise((resolve) => {
        resolveLatest = resolve;
      }),
    );
    mockedApi.generateProjectArchive.mockResolvedValue(
      makeJob({ id: "fresh", status: "queued", download_url: null }),
    );
    mockedApi.getJob.mockResolvedValue(
      makeJob({ id: "fresh", status: "queued", download_url: null }),
    );

    renderTab();
    await userEvent.click(screen.getByTestId("generate-archive-button"));
    await screen.findByTestId("archive-job-polling");

    resolveLatest({ archive: makeJob({ id: "old" }), report: null, retention_days: 7 });

    await waitFor(() =>
      expect(screen.getByTestId("archive-job-polling")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("archive-download-link")).not.toBeInTheDocument();
  });

  it("shows the server's retention period, not a hard-coded one", async () => {
    mockedApi.getLatestProjectExports.mockResolvedValue({
      archive: makeJob({}),
      report: null,
      retention_days: 3,
    });

    renderTab();

    expect(await screen.findByTestId("archive-prepared-at")).toHaveTextContent(
      "Kept for 3 days",
    );
  });

  it("a job that never finishes can always be abandoned with Start over", async () => {
    mockedApi.getLatestProjectExports.mockResolvedValue({
      archive: makeJob({ status: "running", download_url: null, finished_at: null }),
      report: null,
      retention_days: 7,
    });
    mockedApi.getJob.mockResolvedValue(
      makeJob({ status: "running", download_url: null, finished_at: null }),
    );

    renderTab();
    await userEvent.click(await screen.findByTestId("archive-start-over"));

    expect(screen.getByTestId("generate-archive-button")).toBeInTheDocument();
    expect(screen.queryByTestId("archive-job-polling")).not.toBeInTheDocument();
  });
});
