import { useEffect, useRef } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { projectScanJobsApi } from '../api/endpoints';
import type { MapScanJob, MapScanJobStatus } from '../api/types';
import { MAP_LAYER_QUERY_KEYS } from './mapLayerSync';

export const SCAN_JOB_POLL_MS = 1_500;

const ACTIVE_SCAN_JOB_STATUSES: ReadonlySet<MapScanJobStatus> = new Set([
  'queued',
  'running',
  'cancelling',
]);

const TERMINAL_SCAN_JOB_STATUSES: ReadonlySet<MapScanJobStatus> = new Set([
  'completed',
  'failed',
  'cancelled',
  'interrupted',
]);

type ScanJobMutationInput = {
  projectId: string;
  jobId: string;
};

type StartScanJobMutationInput = {
  projectId: string;
};

type ScanClientAction = 'reload' | 'start' | 'cancel' | 'retry' | 'terminal_refresh';

function latestScanJobKey(projectId: string | null) {
  return ['project-scan-job-latest', projectId] as const;
}

function scanJobDetailKey(projectId: string | null, jobId: string | null) {
  return ['project-scan-job', projectId, jobId] as const;
}

function logScanClientEvent(input: {
  action: ScanClientAction;
  status: 'started' | 'completed' | 'failed';
  projectId: string;
  jobId?: string;
  jobStatus?: MapScanJobStatus;
  reason?: string;
}): void {
  console.info('[map-scan-client]', input);
}

function errorCode(error: unknown): string {
  if (error && typeof error === 'object' && 'code' in error && typeof error.code === 'string') {
    return error.code;
  }
  return 'scan_job_request_failed';
}

function assertJobScope(snapshot: MapScanJob, projectId: string, jobId?: string): MapScanJob {
  if (snapshot.project_id !== projectId || (jobId !== undefined && snapshot.job_id !== jobId)) {
    throw new Error('scan_job_scope_mismatch');
  }
  return snapshot;
}

/** Restore and control one project's persisted map-scan job. */
export function useProjectScanJob(projectId: string | null) {
  const queryClient = useQueryClient();
  const terminalRefreshRef = useRef<string | null>(null);

  const latestQuery = useQuery({
    queryKey: latestScanJobKey(projectId),
    queryFn: async ({ signal }) => {
      const snapshot = await projectScanJobsApi.latest(projectId!, signal);
      return snapshot === null ? null : assertJobScope(snapshot, projectId!);
    },
    enabled: projectId !== null,
    retry: false,
  });
  const latestJob = latestQuery.data ?? null;
  const latestJobId = latestJob?.job_id ?? null;

  const detailQuery = useQuery({
    queryKey: scanJobDetailKey(projectId, latestJobId),
    queryFn: async ({ signal }) => assertJobScope(
      await projectScanJobsApi.get(projectId!, latestJobId!, signal),
      projectId!,
      latestJobId!,
    ),
    enabled: projectId !== null && latestJobId !== null,
    retry: false,
    refetchInterval: (query) => {
      const snapshot = (query.state.data as MapScanJob | undefined) ?? latestJob;
      return snapshot && ACTIVE_SCAN_JOB_STATUSES.has(snapshot.status) ? SCAN_JOB_POLL_MS : false;
    },
  });
  const job = detailQuery.data ?? latestJob;

  const storeJob = (snapshot: MapScanJob) => {
    queryClient.setQueryData(latestScanJobKey(snapshot.project_id), snapshot);
    queryClient.setQueryData(scanJobDetailKey(snapshot.project_id, snapshot.job_id), snapshot);
  };

  const startMutation = useMutation<MapScanJob, Error, StartScanJobMutationInput>({
    mutationFn: async ({ projectId: targetProjectId }) => assertJobScope(
      await projectScanJobsApi.start(targetProjectId),
      targetProjectId,
    ),
    onSuccess: storeJob,
  });
  const cancelMutation = useMutation<MapScanJob, Error, ScanJobMutationInput>({
    mutationFn: async ({ projectId: targetProjectId, jobId }) => assertJobScope(
      await projectScanJobsApi.cancel(targetProjectId, jobId),
      targetProjectId,
      jobId,
    ),
    onSuccess: storeJob,
  });
  const retryMutation = useMutation<MapScanJob, Error, ScanJobMutationInput>({
    mutationFn: async ({ projectId: targetProjectId, jobId }) => assertJobScope(
      await projectScanJobsApi.retry(targetProjectId, jobId),
      targetProjectId,
    ),
    onSuccess: storeJob,
  });

  const terminalRefreshKey = job && TERMINAL_SCAN_JOB_STATUSES.has(job.status)
    ? `${job.project_id}\u0000${job.job_id}\u0000${job.status}\u0000${job.updated_at}`
    : null;
  useEffect(() => {
    if (!projectId || !job || job.project_id !== projectId || terminalRefreshKey === null) return;
    if (terminalRefreshRef.current === terminalRefreshKey) return;
    terminalRefreshRef.current = terminalRefreshKey;
    logScanClientEvent({
      action: 'terminal_refresh',
      status: 'completed',
      projectId,
      jobId: job.job_id,
      jobStatus: job.status,
    });
    const queryKeys: ReadonlyArray<readonly unknown[]> = [
      ['projects'],
      ['project-map-overview', projectId],
      ['project-map-changes', projectId],
      ...MAP_LAYER_QUERY_KEYS.map((key) => [key, projectId] as const),
    ];
    void Promise.all(queryKeys.map((queryKey) => queryClient.invalidateQueries({ queryKey })));
  }, [job?.job_id, job?.project_id, job?.status, job?.updated_at, projectId, queryClient, terminalRefreshKey]);

  const reload = async (): Promise<MapScanJob | null> => {
    if (!projectId) throw new Error('project_not_selected');
    const targetProjectId = projectId;
    logScanClientEvent({ action: 'reload', status: 'started', projectId: targetProjectId });
    try {
      const result = await latestQuery.refetch({ throwOnError: true });
      const snapshot = result.data ?? null;
      logScanClientEvent({
        action: 'reload', status: 'completed', projectId: targetProjectId,
        jobId: snapshot?.job_id, jobStatus: snapshot?.status,
      });
      return snapshot;
    } catch (error) {
      logScanClientEvent({
        action: 'reload', status: 'failed', projectId: targetProjectId, reason: errorCode(error),
      });
      throw error;
    }
  };

  const start = async (): Promise<MapScanJob> => {
    if (!projectId) throw new Error('project_not_selected');
    const targetProjectId = projectId;
    logScanClientEvent({ action: 'start', status: 'started', projectId: targetProjectId });
    try {
      const snapshot = await startMutation.mutateAsync({ projectId: targetProjectId });
      logScanClientEvent({
        action: 'start', status: 'completed', projectId: targetProjectId,
        jobId: snapshot.job_id, jobStatus: snapshot.status,
      });
      return snapshot;
    } catch (error) {
      logScanClientEvent({
        action: 'start', status: 'failed', projectId: targetProjectId, reason: errorCode(error),
      });
      throw error;
    }
  };

  const cancel = async (): Promise<MapScanJob> => {
    if (!projectId || !job || job.project_id !== projectId) throw new Error('scan_job_not_selected');
    const input = { projectId, jobId: job.job_id };
    logScanClientEvent({ action: 'cancel', status: 'started', projectId, jobId: job.job_id });
    try {
      const snapshot = await cancelMutation.mutateAsync(input);
      logScanClientEvent({
        action: 'cancel', status: 'completed', projectId,
        jobId: snapshot.job_id, jobStatus: snapshot.status,
      });
      return snapshot;
    } catch (error) {
      logScanClientEvent({
        action: 'cancel', status: 'failed', projectId, jobId: job.job_id, reason: errorCode(error),
      });
      throw error;
    }
  };

  const retry = async (): Promise<MapScanJob> => {
    if (!projectId || !job || job.project_id !== projectId) throw new Error('scan_job_not_selected');
    const input = { projectId, jobId: job.job_id };
    logScanClientEvent({ action: 'retry', status: 'started', projectId, jobId: job.job_id });
    try {
      const snapshot = await retryMutation.mutateAsync(input);
      logScanClientEvent({
        action: 'retry', status: 'completed', projectId,
        jobId: snapshot.job_id, jobStatus: snapshot.status,
      });
      return snapshot;
    } catch (error) {
      logScanClientEvent({
        action: 'retry', status: 'failed', projectId, jobId: job.job_id, reason: errorCode(error),
      });
      throw error;
    }
  };

  const scopedMutationState = (
    mutation: {
      variables?: { projectId: string };
      isPending: boolean;
      isError: boolean;
      error: Error | null;
    },
  ) => {
    const matchesProject = projectId !== null && mutation.variables?.projectId === projectId;
    return {
      isPending: matchesProject && mutation.isPending,
      isError: matchesProject && mutation.isError,
      error: matchesProject ? mutation.error : null,
    };
  };

  return {
    job,
    isActive: job !== null && ACTIVE_SCAN_JOB_STATUSES.has(job.status),
    isReady: job?.status === 'completed' && job.scan_status === 'ready',
    latestQuery,
    detailQuery,
    reload,
    start,
    cancel,
    retry,
    startMutation: scopedMutationState(startMutation),
    cancelMutation: scopedMutationState(cancelMutation),
    retryMutation: scopedMutationState(retryMutation),
  };
}
