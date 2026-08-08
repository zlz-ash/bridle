import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { projectScanJobsApi } from '../../api/endpoints';
import type { MapScanJob, MapScanJobStatus, MapScanStatus } from '../../api/types';
import { SCAN_JOB_POLL_MS, useProjectScanJob } from '../useProjectScanJob';

vi.mock('../../api/endpoints', () => ({
  projectScanJobsApi: {
    start: vi.fn(),
    latest: vi.fn(),
    get: vi.fn(),
    cancel: vi.fn(),
    retry: vi.fn(),
  },
}));

function job(
  status: MapScanJobStatus,
  overrides: Partial<MapScanJob> = {},
): MapScanJob {
  const scanStatus: MapScanStatus = status === 'completed' ? 'ready' : 'scanning_structure';
  return {
    job_id: 'scan-1',
    project_id: 'project-1',
    status,
    phase: status === 'queued' ? 'queued' : 'structure',
    attempt: 1,
    retry_of_job_id: null,
    cancel_requested_at: null,
    progress: {},
    scan_status: scanStatus,
    entity_count: status === 'completed' ? 7 : 0,
    error_code: null,
    recovery_reason: null,
    retryable: status === 'failed' || status === 'cancelled' || status === 'interrupted',
    created_at: '2026-08-02T00:00:00Z',
    started_at: status === 'queued' ? null : '2026-08-02T00:00:01Z',
    finished_at: status === 'completed' ? '2026-08-02T00:00:02Z' : null,
    updated_at: '2026-08-02T00:00:02Z',
    ...overrides,
  };
}

function createClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
}

function wrapper(client: QueryClient) {
  return function Provider({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((promiseResolve, promiseReject) => {
    resolve = promiseResolve;
    reject = promiseReject;
  });
  return { promise, resolve, reject };
}

describe('useProjectScanJob', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.spyOn(console, 'info').mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('restores the latest persisted active job and polls its authoritative detail without starting a new scan', async () => {
    const running = job('running');
    vi.mocked(projectScanJobsApi.latest).mockResolvedValue(running);
    vi.mocked(projectScanJobsApi.get).mockResolvedValue(running);
    const client = createClient();

    const { result } = renderHook(() => useProjectScanJob('project-1'), {
      wrapper: wrapper(client),
    });

    await waitFor(() => expect(result.current.job?.status).toBe('running'));
    await waitFor(() => expect(projectScanJobsApi.get).toHaveBeenCalledWith(
      'project-1',
      'scan-1',
      expect.anything(),
    ));
    expect(projectScanJobsApi.start).not.toHaveBeenCalled();
    expect(result.current.isActive).toBe(true);
  });

  it('keeps polling from the latest active snapshot after an initial detail failure and stops at terminal', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const running = job('running', { updated_at: '2026-08-02T00:00:01Z' });
    const stillRunning = job('running', { entity_count: 4, updated_at: '2026-08-02T00:00:02Z' });
    const completed = job('completed', { updated_at: '2026-08-02T00:00:03Z' });
    vi.mocked(projectScanJobsApi.latest).mockResolvedValue(running);
    vi.mocked(projectScanJobsApi.get)
      .mockRejectedValueOnce(new Error('temporary detail failure'))
      .mockResolvedValueOnce(stillRunning)
      .mockResolvedValueOnce(completed);
    const client = createClient();
    const { result } = renderHook(() => useProjectScanJob('project-1'), {
      wrapper: wrapper(client),
    });

    await waitFor(() => expect(projectScanJobsApi.get).toHaveBeenCalledTimes(1));
    expect(result.current.job?.status).toBe('running');

    await act(async () => { await vi.advanceTimersByTimeAsync(SCAN_JOB_POLL_MS); });
    await waitFor(() => expect(projectScanJobsApi.get).toHaveBeenCalledTimes(2));
    expect(result.current.job?.entity_count).toBe(4);

    await act(async () => { await vi.advanceTimersByTimeAsync(SCAN_JOB_POLL_MS); });
    await waitFor(() => expect(result.current.job?.status).toBe('completed'));
    expect(projectScanJobsApi.get).toHaveBeenCalledTimes(3);

    await act(async () => { await vi.advanceTimersByTimeAsync(SCAN_JOB_POLL_MS * 2); });
    expect(projectScanJobsApi.get).toHaveBeenCalledTimes(3);
  });

  it('can explicitly reload a failed latest-job lookup', async () => {
    vi.mocked(projectScanJobsApi.latest)
      .mockRejectedValueOnce(new Error('temporary latest failure'))
      .mockResolvedValueOnce(null);
    const client = createClient();
    const { result } = renderHook(() => useProjectScanJob('project-1'), {
      wrapper: wrapper(client),
    });

    await waitFor(() => expect(result.current.latestQuery.isError).toBe(true));
    await act(async () => { await result.current.reload(); });

    await waitFor(() => expect(result.current.latestQuery.isSuccess).toBe(true));
    expect(projectScanJobsApi.latest).toHaveBeenCalledTimes(2);
  });

  it('starts only after the returned start action is invoked', async () => {
    const queued = job('queued');
    vi.mocked(projectScanJobsApi.latest).mockResolvedValue(null);
    vi.mocked(projectScanJobsApi.start).mockResolvedValue(queued);
    vi.mocked(projectScanJobsApi.get).mockResolvedValue(queued);
    const client = createClient();
    const { result } = renderHook(() => useProjectScanJob('project-1'), {
      wrapper: wrapper(client),
    });

    await waitFor(() => expect(result.current.latestQuery.isSuccess).toBe(true));
    expect(projectScanJobsApi.start).not.toHaveBeenCalled();

    await act(async () => { await result.current.start(); });

    expect(projectScanJobsApi.start).toHaveBeenCalledWith('project-1');
    await waitFor(() => expect(result.current.job?.job_id).toBe('scan-1'));
  });

  it('uses scan-job cancel and retry endpoints and keeps their authoritative snapshots', async () => {
    const running = job('running');
    const cancelling = job('cancelling', { cancel_requested_at: '2026-08-02T00:00:03Z' });
    vi.mocked(projectScanJobsApi.latest).mockResolvedValue(running);
    vi.mocked(projectScanJobsApi.get).mockResolvedValue(running);
    vi.mocked(projectScanJobsApi.cancel).mockResolvedValue(cancelling);
    const client = createClient();
    const { result, unmount } = renderHook(() => useProjectScanJob('project-1'), {
      wrapper: wrapper(client),
    });
    await waitFor(() => expect(result.current.job?.status).toBe('running'));

    await act(async () => { await result.current.cancel(); });

    expect(projectScanJobsApi.cancel).toHaveBeenCalledWith('project-1', 'scan-1');
    await waitFor(() => expect(result.current.job?.status).toBe('cancelling'));
    unmount();

    const failed = job('failed', {
      job_id: 'scan-2',
      error_code: 'structure_scan_failed',
      retryable: true,
    });
    const retried = job('queued', {
      job_id: 'scan-3',
      attempt: 2,
      retry_of_job_id: 'scan-2',
    });
    vi.mocked(projectScanJobsApi.latest).mockResolvedValue(failed);
    vi.mocked(projectScanJobsApi.get).mockResolvedValue(failed);
    vi.mocked(projectScanJobsApi.retry).mockResolvedValue(retried);
    const retryClient = createClient();
    const retryRender = renderHook(() => useProjectScanJob('project-1'), {
      wrapper: wrapper(retryClient),
    });
    await waitFor(() => expect(retryRender.result.current.job?.status).toBe('failed'));

    await act(async () => { await retryRender.result.current.retry(); });

    expect(projectScanJobsApi.retry).toHaveBeenCalledWith('project-1', 'scan-2');
    await waitFor(() => expect(retryRender.result.current.job?.job_id).toBe('scan-3'));
  });

  it('refreshes project and every map query family when a job becomes terminal', async () => {
    const completed = job('completed');
    vi.mocked(projectScanJobsApi.latest).mockResolvedValue(completed);
    vi.mocked(projectScanJobsApi.get).mockResolvedValue(completed);
    const client = createClient();
    const invalidate = vi.spyOn(client, 'invalidateQueries');

    renderHook(() => useProjectScanJob('project-1'), { wrapper: wrapper(client) });

    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['projects'] }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['project-map-overview', 'project-1'] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['project-map-changes', 'project-1'] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['project-map-code-entities', 'project-1'] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['project-map-arbitration', 'project-1'] });
  });

  it('does not let a late previous-project response replace the selected project job', async () => {
    const oldProject = deferred<MapScanJob | null>();
    const current = job('completed', { job_id: 'scan-2', project_id: 'project-2' });
    vi.mocked(projectScanJobsApi.latest).mockImplementation((projectId) => (
      projectId === 'project-1' ? oldProject.promise : Promise.resolve(current)
    ));
    vi.mocked(projectScanJobsApi.get).mockResolvedValue(current);
    const client = createClient();
    const { result, rerender } = renderHook(
      ({ projectId }) => useProjectScanJob(projectId),
      { initialProps: { projectId: 'project-1' as string | null }, wrapper: wrapper(client) },
    );

    rerender({ projectId: 'project-2' });
    await waitFor(() => expect(result.current.job?.project_id).toBe('project-2'));
    oldProject.resolve(job('running'));
    await act(async () => { await oldProject.promise; });

    expect(result.current.job?.project_id).toBe('project-2');
  });

  it('does not expose a previous project start pending or error after switching projects', async () => {
    const oldStart = deferred<MapScanJob>();
    vi.mocked(projectScanJobsApi.latest).mockResolvedValue(null);
    vi.mocked(projectScanJobsApi.start).mockReturnValue(oldStart.promise);
    const client = createClient();
    const { result, rerender } = renderHook(
      ({ projectId }) => useProjectScanJob(projectId),
      { initialProps: { projectId: 'project-1' as string | null }, wrapper: wrapper(client) },
    );
    await waitFor(() => expect(result.current.latestQuery.isSuccess).toBe(true));

    let oldRequest!: Promise<MapScanJob>;
    act(() => { oldRequest = result.current.start(); });
    await waitFor(() => expect(result.current.startMutation.isPending).toBe(true));

    rerender({ projectId: 'project-2' });
    await waitFor(() => expect(result.current.latestQuery.isSuccess).toBe(true));
    expect(result.current.startMutation.isPending).toBe(false);

    await act(async () => {
      oldStart.reject(new Error('old project start failed'));
      await oldRequest.catch(() => undefined);
    });
    expect(result.current.startMutation.isError).toBe(false);
  });
});
