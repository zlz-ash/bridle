import { apiClient } from './client';
import type {
  ChatMessage,
  ProjectRead,
  ProjectSession,
  PlanMapNode,
  PlanMapOverview,
  PlanMapPage,
  PlanMapChanges,
  CodeEntityPage,
  PathSlice,
  CodeRelationPage,
  SemanticAnnotationPage,
  BlindSpotPage,
  BoundaryOverview,
  InterfaceContractArtifactPage,
  MapScanJob,
  MapArbitrationPage,
  MapArbitrationResolution,
  ModuleCandidate,
  ModuleCandidatePage,
  ModuleInterfaceCandidate,
  ModuleInterfaceCandidatePage,
  Turn,
  TurnSubmit,
} from './types';

export type HealthResponse = {
  status: string;
  version: string;
  workspace: string;
  db: string;
  uptime_seconds: number;
  events_subscribers: number;
  observability: {
    mode: 'off' | 'local_langfuse';
    status: 'off' | 'ready' | 'degraded';
    pending_count: number;
    last_error_code: string | null;
  };
};

export const healthApi = {
  get: () => apiClient.get<HealthResponse>('/health').then((r) => r.data),
};

export type ProjectDirectoryPick =
  | {
      status: 'picked';
      name: string;
      path: string;
    }
  | {
      status: 'cancelled';
      name: null;
      path: null;
    };

/** Project endpoints; path input exits as a persisted project record. */
export const projectsApi = {
  list: () => apiClient.get<{ projects: ProjectRead[] }>('/projects').then((response) => response.data),
  pickDirectory: () =>
    apiClient
      .post<ProjectDirectoryPick>('/projects/pick-directory', {}, { timeout: 0 })
      .then((response) => response.data),
  open: (path: string) =>
    apiClient.post<ProjectRead>('/projects/open', { path }).then((response) => response.data),
};

/** Session endpoints; writes accept a turn and all reads return persisted facts. */
export const projectSessionsApi = {
  list: (projectId: string) =>
    apiClient.get<ProjectSession[]>('/sessions', { params: { project_id: projectId } })
      .then((response) => response.data),
  create: (projectId: string) =>
    apiClient.post<ProjectSession>('/sessions', { project_id: projectId })
      .then((response) => response.data),
  changeRole: (sessionId: string, role: ProjectSession['role'], confirmed: boolean) =>
    apiClient.post<ProjectSession>(`/sessions/${sessionId}/role`, {
      role,
      actor: 'user',
      confirmed,
    }).then((response) => response.data),
  messages: (sessionId: string) =>
    apiClient.get<ChatMessage[]>(`/sessions/${sessionId}/messages`).then((response) => response.data),
  submitTurn: (sessionId: string, input: TurnSubmit, signal?: AbortSignal) =>
    apiClient.post<Turn>(`/sessions/${sessionId}/turns`, input, { signal })
      .then((response) => response.data),
  getTurn: (turnId: string, signal?: AbortSignal) =>
    apiClient.get<Turn>(`/turns/${turnId}`, { signal }).then((response) => response.data),
  listTurns: (sessionId: string, signal?: AbortSignal) =>
    apiClient.get<Turn[]>(`/sessions/${sessionId}/turns`, { signal }).then((response) => response.data),
  cancelTurn: (turnId: string, signal?: AbortSignal) =>
    apiClient.post<Turn>(`/turns/${turnId}/cancel`, undefined, { signal })
      .then((response) => response.data),
};

/** Persistent map-scan jobs; only explicit start/retry calls create work. */
export const projectScanJobsApi = {
  start: (projectId: string) =>
    apiClient.post<MapScanJob>(`/projects/${projectId}/scan-jobs`).then((response) => response.data),
  latest: (projectId: string, signal?: AbortSignal) =>
    apiClient.get<MapScanJob | null>(`/projects/${projectId}/scan-jobs/latest`, { signal })
      .then((response) => response.data),
  get: (projectId: string, jobId: string, signal?: AbortSignal) =>
    apiClient.get<MapScanJob>(`/projects/${projectId}/scan-jobs/${jobId}`, { signal })
      .then((response) => response.data),
  cancel: (projectId: string, jobId: string) =>
    apiClient.post<MapScanJob>(`/projects/${projectId}/scan-jobs/${jobId}/cancel`)
      .then((response) => response.data),
  retry: (projectId: string, jobId: string) =>
    apiClient.post<MapScanJob>(`/projects/${projectId}/scan-jobs/${jobId}/retry`)
      .then((response) => response.data),
};

/** Plan-map endpoints; project/node inputs exit as progressive map slices. */
export const projectMapApi = {
  overview: (projectId: string) =>
    apiClient.get<PlanMapOverview>(`/projects/${projectId}/map/overview`)
      .then((response) => response.data),
  children: (projectId: string, parentId: string | null, cursor?: string, limit = 100) =>
    apiClient.get<PlanMapPage>(`/projects/${projectId}/map/children`, {
      params: { parent_id: parentId, cursor, limit },
    }).then((response) => response.data),
  node: (projectId: string, nodeId: string) =>
    apiClient.get<PlanMapNode>(`/projects/${projectId}/map/nodes/${nodeId}`)
      .then((response) => response.data),
  changes: (projectId: string, afterSeq: number, limit = 100, signal?: AbortSignal) =>
    apiClient.get<PlanMapChanges>(`/projects/${projectId}/map/changes`, {
      params: { after_seq: afterSeq, limit },
      signal,
    }).then((response) => response.data),
  codeEntities: (projectId: string, cursor?: string, limit = 200) =>
    apiClient.get<CodeEntityPage>(`/projects/${projectId}/map/code-entities`, {
      params: { cursor, limit },
    }).then((response) => response.data),
  pathSlice: (projectId: string, path: string, signal?: AbortSignal) =>
    apiClient.get<PathSlice>(`/projects/${projectId}/map/path-slice`, {
      params: { path },
      signal,
    }).then((response) => response.data),
  codeRelations: (projectId: string, cursor?: string, limit = 200) =>
    apiClient.get<CodeRelationPage>(`/projects/${projectId}/map/code-relations`, {
      params: { cursor, limit },
    }).then((response) => response.data),
  semanticAnnotations: (projectId: string, cursor?: string, limit = 200) =>
    apiClient.get<SemanticAnnotationPage>(`/projects/${projectId}/map/semantic-annotations`, {
      params: { cursor, limit },
    }).then((response) => response.data),
  blindSpots: (projectId: string, status = 'open', limit = 100) =>
    apiClient.get<BlindSpotPage>(`/projects/${projectId}/map/blind-spots`, {
      params: { status, limit },
    }).then((response) => response.data),
  boundaries: (projectId: string, limit = 10) =>
    apiClient.get<BoundaryOverview>(`/projects/${projectId}/map/boundaries`, {
      params: { limit },
    }).then((response) => response.data),
  moduleCandidates: (projectId: string, status?: ModuleCandidate['status'], includeFiles = true) =>
    apiClient.get<ModuleCandidatePage>(`/projects/${projectId}/map/module-candidates`, {
      params: { status, include_files: includeFiles },
    }).then((response) => response.data),
  setModuleCandidateStatus: (projectId: string, candidateId: string, status: 'confirmed' | 'rejected') =>
    apiClient.post<ModuleCandidate>(`/projects/${projectId}/map/module-candidates/${candidateId}/status`, {
      status,
      actor: 'human',
    }).then((response) => response.data),
  moduleInterfaceCandidates: (projectId: string, status?: ModuleInterfaceCandidate['status']) =>
    apiClient.get<ModuleInterfaceCandidatePage>(`/projects/${projectId}/map/module-interface-candidates`, {
      params: { status },
    }).then((response) => response.data),
  setModuleInterfaceCandidateStatus: (
    projectId: string,
    candidateId: string,
    status: 'confirmed' | 'rejected',
  ) =>
    apiClient.post<ModuleInterfaceCandidate>(
      `/projects/${projectId}/map/module-interface-candidates/${candidateId}/status`,
      { status, actor: 'human' },
    ).then((response) => response.data),
  interfaceContracts: (projectId: string, status?: InterfaceContractArtifactPage['items'][number]['status']) =>
    apiClient.get<InterfaceContractArtifactPage>(`/projects/${projectId}/map/interface-contracts`, {
      params: { status },
    }).then((response) => response.data),
  arbitration: (projectId: string) =>
    apiClient.get<MapArbitrationPage>(`/projects/${projectId}/map/arbitration`)
      .then((response) => response.data),
  resolveArbitration: (
    projectId: string,
    objectionId: string,
    decision: 'accepted' | 'rejected',
  ) =>
    apiClient.post<MapArbitrationResolution>(
      `/projects/${projectId}/map/arbitration/${objectionId}/resolve`,
      { decision, resolution: {}, actor: 'human' },
    ).then((response) => response.data),
};
