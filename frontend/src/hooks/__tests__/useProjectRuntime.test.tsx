import { AxiosError } from 'axios';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useProgressivePlanMap, useProjectRuntime } from '../useProjectRuntime';
import { logTurnClientEvent } from '../useTurnEvents';
import { projectMapApi, projectSessionsApi, projectsApi } from '../../api/endpoints';
import { ApiError, parseApiError } from '../../api/client';
import type { ProjectRead, ProjectSession, Turn, TurnStatus } from '../../api/types';

vi.mock('../../api/client', async () => {
  const actual = await vi.importActual<typeof import('../../api/client')>('../../api/client');
  return {
    ...actual,
    parseApiError: vi.fn(actual.parseApiError),
  };
});

vi.mock('../useTurnEvents', async () => {
  const actual = await vi.importActual<typeof import('../useTurnEvents')>('../useTurnEvents');
  return {
    ...actual,
    useTurnEvents: vi.fn(),
    logTurnClientEvent: vi.fn(),
  };
});

vi.mock('../../api/endpoints', () => ({
  projectsApi: {
    list: vi.fn(),
    open: vi.fn(),
  },
  projectSessionsApi: {
    list: vi.fn(),
    create: vi.fn(),
    messages: vi.fn(),
    changeRole: vi.fn(),
    submitTurn: vi.fn(),
    getTurn: vi.fn(),
    listTurns: vi.fn(),
    cancelTurn: vi.fn(),
  },
  projectMapApi: {
    overview: vi.fn(),
    children: vi.fn(),
    changes: vi.fn(),
  },
}));

function wrapper(client: QueryClient) {
  return function Provider({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

function project(overrides: Partial<ProjectRead> = {}): ProjectRead {
  return {
    id: 'project-1',
    path: 'D:\\workspace',
    name: 'workspace',
    available: true,
    scan_status: 'ready',
    can_chat: true,
    can_edit_plan: true,
    readiness_reason: null,
    last_opened_at: '2026-08-01T00:00:00Z',
    ...overrides,
  };
}

function session(overrides: Partial<ProjectSession> = {}): ProjectSession {
  return {
    id: 'session-1',
    project_id: 'project-1',
    project_path: 'D:\\workspace',
    title: 'New conversation',
    role: 'planning',
    status: 'active',
    available: true,
    readonly_reason: null,
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    ...overrides,
  };
}

function turn(status: TurnStatus, overrides: Partial<Turn> = {}): Turn {
  return {
    turn_id: 'turn-1',
    session_id: 'session-1',
    project_id: 'project-1',
    user_message_id: 'message-1',
    status,
    attempt: 1,
    version: 1,
    snapshot_hash: 'snapshot-1',
    role: 'planning',
    node_id: null,
    candidate_id: null,
    map_revision: '1',
    provider_request_state: 'not_started',
    result_message_id: null,
    error_code: null,
    error_summary: null,
    retryable: false,
    cancel_requested_at: null,
    queued_at: '2026-08-01T00:00:00Z',
    started_at: null,
    provider_started_at: null,
    waiting_child_at: null,
    finished_at: null,
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    ...overrides,
  };
}

function responseError(status: number, data: unknown) {
  const error = new AxiosError('Authorization: Bearer sk-runtime-secret', 'ERR_BAD_RESPONSE');
  Object.defineProperty(error, 'response', {
    configurable: true,
    value: { status, data },
  });
  return error;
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

const LAST_SESSION_STORAGE_KEY = 'bridle:last-session-by-project:v1';

async function activate(
  result: { current: ReturnType<typeof useProjectRuntime> },
  activeProject = project(),
  activeSession = session(),
) {
  vi.mocked(projectsApi.open).mockResolvedValue(activeProject);
  vi.mocked(projectSessionsApi.create).mockResolvedValue(activeSession);
  await act(async () => { await result.current.openProject(activeProject.path); });
  await act(async () => { await result.current.createSession(); });
}

describe('useProjectRuntime', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    vi.mocked(projectsApi.list).mockResolvedValue({ projects: [] });
    vi.mocked(projectSessionsApi.list).mockResolvedValue([]);
    vi.mocked(projectSessionsApi.messages).mockResolvedValue([]);
    vi.mocked(projectSessionsApi.listTurns).mockResolvedValue([]);
  });

  it('starts without an active project and blocks chat', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });

    await waitFor(() => expect(result.current.projectsQuery.isSuccess).toBe(true));
    expect(result.current.activeProject).toBeNull();
    expect(result.current.activeSession).toBeNull();
    expect(result.current.chatDisabled).toBe(true);
    expect(projectSessionsApi.listTurns).not.toHaveBeenCalled();
  });

  it('restores the remembered valid session for the selected project', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const first = session({ id: 'session-1', title: 'Newest' });
    const remembered = session({
      id: 'session-2',
      title: 'Remembered',
      updated_at: '2026-07-31T00:00:00Z',
    });
    const created = session({ id: 'session-3', title: 'Created' });
    vi.mocked(projectsApi.list).mockResolvedValue({ projects: [project()] });
    vi.mocked(projectSessionsApi.list).mockResolvedValue([first, remembered]);
    vi.mocked(projectSessionsApi.create).mockResolvedValue(created);
    localStorage.setItem(LAST_SESSION_STORAGE_KEY, JSON.stringify({
      'project-1': 'session-2',
    }));
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.projectsQuery.isSuccess).toBe(true));

    act(() => result.current.selectProject('project-1'));

    await waitFor(() => expect(result.current.activeSession?.id).toBe('session-2'));
    act(() => result.current.selectSession('session-1'));
    expect(JSON.parse(localStorage.getItem(LAST_SESSION_STORAGE_KEY)!)).toEqual({
      'project-1': 'session-1',
    });

    await act(async () => { await result.current.createSession(); });
    expect(result.current.activeSession?.id).toBe('session-3');
    expect(JSON.parse(localStorage.getItem(LAST_SESSION_STORAGE_KEY)!)).toEqual({
      'project-1': 'session-3',
    });
  });

  it('falls back safely without leaking remembered sessions across projects', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const projectA = project({ id: 'project-a', name: 'A', path: 'D:\\A' });
    const projectB = project({ id: 'project-b', name: 'B', path: 'D:\\B' });
    const projectC = project({ id: 'project-c', name: 'C', path: 'D:\\C' });
    const sessionA = session({ id: 'session-a', project_id: 'project-a', project_path: 'D:\\A' });
    const sessionB = session({ id: 'session-b', project_id: 'project-b', project_path: 'D:\\B' });
    vi.mocked(projectsApi.list).mockResolvedValue({ projects: [projectA, projectB, projectC] });
    vi.mocked(projectSessionsApi.list).mockImplementation(async (projectId) => {
      if (projectId === 'project-a') return [sessionA];
      if (projectId === 'project-b') return [sessionB];
      return [];
    });
    localStorage.setItem(LAST_SESSION_STORAGE_KEY, JSON.stringify({
      'project-a': 'missing-session',
      'project-b': 'session-b',
    }));
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.projectsQuery.isSuccess).toBe(true));

    act(() => result.current.selectProject('project-a'));
    await waitFor(() => expect(result.current.activeSession?.id).toBe('session-a'));

    act(() => result.current.selectProject('project-b'));
    await waitFor(() => expect(result.current.activeSession?.id).toBe('session-b'));

    act(() => result.current.selectProject('project-a'));
    await waitFor(() => expect(result.current.activeSession?.id).toBe('session-a'));

    act(() => result.current.selectProject('project-c'));
    await waitFor(() => expect(result.current.sessionsQuery.isSuccess).toBe(true));
    expect(result.current.activeSession).toBeNull();
  });

  it('keeps session loading available and logs a sanitized storage read failure', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const fallback = session();
    vi.mocked(projectsApi.list).mockResolvedValue({ projects: [project()] });
    vi.mocked(projectSessionsApi.list).mockResolvedValue([fallback]);
    const getItem = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('D:\\private\\workspace secret-message');
    });
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.projectsQuery.isSuccess).toBe(true));

    act(() => result.current.selectProject('project-1'));

    await waitFor(() => expect(result.current.activeSession?.id).toBe('session-1'));
    expect(logTurnClientEvent).toHaveBeenCalledWith({
      action: 'session.preference.read',
      status: 'failed',
      projectId: 'project-1',
      sessionId: '',
      reason: 'storage_unavailable',
    });
    const serializedLogs = JSON.stringify(vi.mocked(logTurnClientEvent).mock.calls);
    expect(serializedLogs).not.toContain('private');
    expect(serializedLogs).not.toContain('secret-message');
    getItem.mockRestore();
  });

  it('activates only after explicit open and creates a planning session', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await activate(result);

    expect(result.current.activeProject?.id).toBe('project-1');
    expect(result.current.activeSession?.role).toBe('planning');
    expect(result.current.chatDisabled).toBe(false);
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledWith('session-1', expect.anything()));
  });

  it('keeps chat blocked when the backend map gate is not ready', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const gatedProject = project({
      scan_status: 'needs_arbitration',
      can_chat: false,
      can_edit_plan: false,
      readiness_reason: 'pending_user_decision',
    });
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await activate(result, gatedProject);

    expect(result.current.chatDisabled).toBe(true);
    expect(result.current.chatDisabledReason).toBe('pending_user_decision');
  });

  it('updates the selected project gate from refreshed persisted project facts', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const scanning = project({
      scan_status: 'scanning_structure',
      can_chat: false,
      can_edit_plan: false,
      readiness_reason: 'scan_in_progress',
    });
    const ready = project();
    vi.mocked(projectsApi.list).mockResolvedValueOnce({ projects: [scanning] });
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.projectsQuery.isSuccess).toBe(true));

    act(() => result.current.selectProject('project-1'));
    expect(result.current.activeProject?.can_chat).toBe(false);

    vi.mocked(projectsApi.list).mockResolvedValue({ projects: [ready] });
    await act(async () => { await result.current.projectsQuery.refetch(); });

    await waitFor(() => expect(result.current.activeProject?.scan_status).toBe('ready'));
    expect(result.current.activeProject?.can_chat).toBe(true);
    expect(result.current.chatDisabledReason).toBe('Start a new conversation to chat');
  });

  it('revokes chat when refreshed persisted project facts become stale', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const ready = project();
    const stale = project({
      scan_status: 'stale',
      can_chat: false,
      can_edit_plan: false,
      readiness_reason: 'project_changed',
    });
    vi.mocked(projectsApi.list).mockResolvedValueOnce({ projects: [ready] });
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.projectsQuery.isSuccess).toBe(true));

    act(() => result.current.selectProject('project-1'));
    expect(result.current.activeProject?.can_chat).toBe(true);

    vi.mocked(projectsApi.list).mockResolvedValue({ projects: [stale] });
    await act(async () => { await result.current.projectsQuery.refetch(); });

    await waitFor(() => expect(result.current.activeProject?.scan_status).toBe('stale'));
    expect(result.current.activeProject?.can_chat).toBe(false);
    expect(result.current.chatDisabled).toBe(true);
    expect(result.current.chatDisabledReason).toBe('project_changed');
  });

  it('submits one 202 turn and follows queued through GET running/waiting-child/completed facts', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const queued = turn('queued', { node_id: 'node-1' });
    vi.mocked(projectSessionsApi.listTurns)
      .mockResolvedValueOnce([])
      .mockResolvedValue([queued]);
    vi.mocked(projectSessionsApi.submitTurn).mockResolvedValue(queued);
    vi.mocked(projectSessionsApi.getTurn)
      .mockResolvedValueOnce(turn('running', { node_id: 'node-1', version: 2 }))
      .mockResolvedValueOnce(turn('waiting_child', { node_id: 'node-1', version: 3 }))
      .mockResolvedValueOnce(turn('completed', { node_id: 'node-1', version: 4 }));
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await activate(result, project(), session({ role: 'executing' }));

    await act(async () => { await result.current.submitTurn('execute', 'node-1'); });

    const request = vi.mocked(projectSessionsApi.submitTurn).mock.calls[0];
    expect(request[0]).toBe('session-1');
    expect(request[1]).toEqual({
      content: 'execute',
      node_id: 'node-1',
      idempotency_key: expect.any(String),
    });
    expect(request[1].idempotency_key.length).toBeGreaterThan(8);
    await waitFor(() => expect(result.current.latestTurn?.status).toBe('running'));

    await act(async () => { await result.current.latestTurnQuery.refetch(); });
    await waitFor(() => expect(result.current.latestTurn?.status).toBe('waiting_child'));
    await act(async () => { await result.current.latestTurnQuery.refetch(); });
    await waitFor(() => expect(result.current.latestTurn?.status).toBe('completed'));
  });

  it('does not let a delayed lower-version detail response regress a failed list snapshot', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const failed = turn('failed', {
      version: 5,
      error_code: 'provider_unavailable',
      finished_at: '2026-08-01T00:00:05Z',
    });
    const staleDetail = deferred<Turn>();
    vi.mocked(projectSessionsApi.listTurns).mockResolvedValue([failed]);
    vi.mocked(projectSessionsApi.getTurn).mockReturnValue(staleDetail.promise);
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await activate(result);

    await waitFor(() => expect(result.current.latestTurn).toEqual(failed));
    await waitFor(() => expect(projectSessionsApi.getTurn).toHaveBeenCalledWith('turn-1', expect.anything()));

    await act(async () => {
      staleDetail.resolve(turn('running', { version: 2 }));
      await staleDetail.promise;
    });

    await waitFor(() => expect(result.current.latestTurnQuery.isFetching).toBe(false));
    expect(result.current.latestTurnQuery.data).toEqual(failed);
    expect(result.current.latestTurn).toEqual(failed);
  });

  it('retry submits the persisted user message with a fresh idempotency key', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const failed = turn('failed', { error_code: 'provider_unavailable' });
    vi.mocked(projectSessionsApi.messages).mockResolvedValue([{
      id: failed.user_message_id,
      session_id: failed.session_id,
      role: 'user',
      content: 'retry this',
      tool_calls: null,
      tool_result: null,
      created_at: '2026-08-01T00:00:00Z',
    }]);
    vi.mocked(projectSessionsApi.submitTurn)
      .mockResolvedValueOnce(failed)
      .mockResolvedValueOnce(turn('queued', { turn_id: 'turn-2', attempt: 1 }));
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await activate(result);
    await waitFor(() => expect(result.current.messages).toHaveLength(1));

    await act(async () => { await result.current.submitTurn('retry this'); });
    await act(async () => { await result.current.retryTurn(failed); });

    const firstInput = vi.mocked(projectSessionsApi.submitTurn).mock.calls[0][1];
    const secondInput = vi.mocked(projectSessionsApi.submitTurn).mock.calls[1][1];
    expect(secondInput.content).toBe('retry this');
    expect(secondInput.idempotency_key).not.toBe(firstInput.idempotency_key);
  });

  it('normalizes a rejected POST without writing optimistic conversation state', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const baseline = [{
      id: 'message-0', session_id: 'session-1', role: 'assistant' as const, content: 'ready',
      tool_calls: null, tool_result: null, created_at: '2026-08-01T00:00:00Z',
    }];
    const transportError = responseError(503, {
      error: {
        code: 'upstream_provider_error',
        message: 'Authorization: Bearer sk-response-secret',
        details: { upstream_status: 503, retryable: true, body: 'raw-body-secret' },
      },
    });
    vi.mocked(projectSessionsApi.messages).mockResolvedValue(baseline);
    vi.mocked(projectSessionsApi.submitTurn).mockRejectedValue(transportError);
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await activate(result);
    await waitFor(() => expect(result.current.messages).toEqual(baseline));

    let callerError: unknown;
    await act(async () => {
      try {
        await result.current.submitTurn('continue');
      } catch (error) {
        callerError = error;
      }
    });

    expect(callerError).toBeInstanceOf(ApiError);
    expect(result.current.submitError).toBe(callerError);
    expect(parseApiError).toHaveBeenCalledWith(transportError);
    expect(client.getQueryData(['project-messages', 'session-1'])).toEqual(baseline);
  });

  it('does not let a late old-session POST mutate the newly selected session', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const sessionOne = session();
    const sessionTwo = session({ id: 'session-2', title: 'Second' });
    const pending = deferred<Turn>();
    vi.mocked(projectsApi.list).mockResolvedValue({ projects: [project()] });
    vi.mocked(projectSessionsApi.list).mockResolvedValue([sessionOne, sessionTwo]);
    vi.mocked(projectSessionsApi.submitTurn).mockReturnValue(pending.promise);
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await act(async () => { await result.current.openProject('D:\\workspace'); });
    await waitFor(() => expect(result.current.sessions).toHaveLength(2));
    act(() => result.current.selectSession('session-1'));

    let oldRequest!: Promise<Turn>;
    act(() => { oldRequest = result.current.submitTurn('old session'); });
    await waitFor(() => expect(result.current.isSubmitting).toBe(true));
    act(() => result.current.selectSession('session-2'));
    expect(result.current.isSubmitting).toBe(false);

    await act(async () => {
      pending.resolve(turn('queued'));
      await oldRequest;
    });

    expect(result.current.activeSession?.id).toBe('session-2');
    expect(result.current.latestTurn).toBeNull();
    expect(result.current.submitError).toBeNull();
  });

  it('cancels an active turn and replaces it with the authoritative cancelled snapshot', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const running = turn('running');
    const cancelled = turn('cancelled', { version: 2, finished_at: '2026-08-01T00:00:02Z' });
    vi.mocked(projectSessionsApi.listTurns).mockResolvedValue([running]);
    vi.mocked(projectSessionsApi.getTurn).mockResolvedValue(running);
    vi.mocked(projectSessionsApi.cancelTurn).mockResolvedValue(cancelled);
    const { result } = renderHook(() => useProjectRuntime(), { wrapper: wrapper(client) });
    await activate(result);
    await act(async () => { await result.current.turnsQuery.refetch(); });
    await waitFor(() => expect(result.current.activeTurn?.status).toBe('running'));

    await act(async () => { await result.current.cancelTurn('turn-1'); });

    expect(projectSessionsApi.cancelTurn).toHaveBeenCalledWith('turn-1');
    await waitFor(() => expect(result.current.latestTurn?.status).toBe('cancelled'));
  });
});

describe('useProgressivePlanMap', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(projectMapApi.overview).mockResolvedValue({
      project_id: 'project-1', scan_status: 'ready', can_chat: true, can_edit_plan: true,
      readiness_reason: null, plan_node_count: 2,
      code_entity_count: 0, change_seq: 1,
      roots: [{
        id: 'root', parent_id: null, order: 0, title: 'Root', goal: 'Root',
        node_type: 'code_change', status: 'pending', depends_on: [],
      }],
    });
    vi.mocked(projectMapApi.children).mockResolvedValue({
      items: [{
        id: 'child', parent_id: 'root', order: 0, title: 'Child', goal: 'Child',
        node_type: 'code_change', status: 'pending', depends_on: [],
      }],
      next_cursor: null,
    });
    vi.mocked(projectMapApi.changes).mockResolvedValue({ items: [], last_seq: 1 });
  });

  it('loads roots then merges only requested children', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useProgressivePlanMap('project-1'), { wrapper: wrapper(client) });

    await waitFor(() => expect(result.current.nodes.map((node) => node.id)).toEqual(['root']));
    await act(async () => { await result.current.expand('root'); });

    expect(result.current.nodes.map((node) => node.id)).toEqual(['root', 'child']);
    expect(projectMapApi.children).toHaveBeenCalledWith('project-1', 'root', undefined, 100);
  });
});
