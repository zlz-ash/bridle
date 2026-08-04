import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ProjectAppShell } from '../ProjectAppShell';
import { useProgressivePlanMap, useProjectRuntime } from '../../hooks/useProjectRuntime';
import { useProjectMapLayers } from '../../hooks/useProjectMapLayers';
import { useProjectScanJob } from '../../hooks/useProjectScanJob';
import { useSystemHealth } from '../../hooks/useSystemHealth';
import { ApiError } from '../../api/client';
import type { MapScanJob, MapScanJobStatus, MapScanStatus, Turn, TurnStatus } from '../../api/types';

vi.mock('../../hooks/useProjectRuntime', () => ({
  useProjectRuntime: vi.fn(),
  useProgressivePlanMap: vi.fn(),
}));
vi.mock('../../hooks/useProjectMapLayers', () => ({
  useProjectMapLayers: vi.fn(),
}));
vi.mock('../../hooks/useProjectScanJob', () => ({
  useProjectScanJob: vi.fn(),
}));
vi.mock('../../hooks/useSystemHealth', () => ({
  useSystemHealth: vi.fn(),
}));

function healthSnapshot(
  mode: 'off' | 'local_langfuse',
  status: 'off' | 'ready' | 'degraded',
  pendingCount = 0,
) {
  return {
    status: status === 'degraded' ? 'degraded' : 'ok',
    version: '0.1.0',
    workspace: 'D:\\workspace',
    db: 'ok',
    uptime_seconds: 10,
    events_subscribers: 0,
    observability: {
      mode,
      status,
      pending_count: pendingCount,
      last_error_code: status === 'degraded' ? 'observability_export_failed' : null,
    },
  };
}

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

function runtime(overrides: Record<string, unknown> = {}) {
  return {
    projectsQuery: { isLoading: false, isError: false },
    sessionsQuery: { isLoading: false, isError: false },
    messagesQuery: { isLoading: false, isError: false },
    turnsQuery: { isLoading: false, isError: false },
    latestTurnQuery: { isLoading: false, isError: false },
    activeProject: null,
    activeSession: null,
    projects: [],
    sessions: [],
    messages: [],
    turns: [],
    latestTurn: null,
    activeTurn: null,
    chatDisabled: true,
    chatDisabledReason: 'Open a project to chat',
    selectProject: vi.fn(),
    selectSession: vi.fn(),
    openProject: vi.fn(),
    createSession: vi.fn(),
    changeRole: vi.fn(),
    submitTurn: vi.fn(),
    cancelTurn: vi.fn(),
    retryTurn: vi.fn(),
    submitError: null,
    isSubmitting: false,
    openMutation: { isPending: false, isError: false },
    createSessionMutation: { isPending: false, isError: false },
    roleMutation: { isPending: false, isError: false },
    submitMutation: { isPending: false, isError: false, error: null, reset: vi.fn() },
    cancelMutation: { isPending: false, isError: false, error: null, reset: vi.fn() },
    ...overrides,
  };
}

const activeProject = {
  id: 'project-1', name: 'workspace', path: 'D:\\workspace', available: true,
  scan_status: 'ready', can_chat: true, can_edit_plan: true, readiness_reason: null,
  last_opened_at: '2026-08-01T00:00:00Z',
};

const activeSession = {
  id: 'session-1', project_id: 'project-1', project_path: 'D:\\workspace',
  title: 'New conversation', role: 'planning' as const, status: 'active',
  available: true, readonly_reason: null, created_at: '2026-08-01T00:00:00Z',
  updated_at: '2026-08-01T00:00:00Z',
};

function scanJob(
  status: MapScanJobStatus,
  overrides: Partial<MapScanJob> = {},
): MapScanJob {
  const scanStatus: MapScanStatus = status === 'completed' ? 'ready' : 'scanning_structure';
  return {
    job_id: 'scan-1', project_id: 'project-1', status,
    phase: status === 'queued' ? 'queued' : 'structure', attempt: 1,
    retry_of_job_id: null, cancel_requested_at: null, progress: {},
    scan_status: scanStatus, entity_count: status === 'completed' ? 7 : 0,
    error_code: null, recovery_reason: null,
    retryable: status === 'failed' || status === 'cancelled' || status === 'interrupted',
    created_at: '2026-08-02T00:00:00Z',
    started_at: status === 'queued' ? null : '2026-08-02T00:00:01Z',
    finished_at: status === 'completed' ? '2026-08-02T00:00:02Z' : null,
    updated_at: '2026-08-02T00:00:02Z',
    ...overrides,
  };
}

function scanRuntime(snapshot: MapScanJob | null, overrides: Record<string, unknown> = {}) {
  return {
    job: snapshot,
    isActive: snapshot !== null && ['queued', 'running', 'cancelling'].includes(snapshot.status),
    isReady: snapshot?.status === 'completed' && snapshot.scan_status === 'ready',
    latestQuery: { isLoading: false, isError: false },
    detailQuery: { isLoading: false, isError: false },
    start: vi.fn(),
    cancel: vi.fn(),
    retry: vi.fn(),
    reload: vi.fn(),
    startMutation: { isPending: false, isError: false },
    cancelMutation: { isPending: false, isError: false },
    retryMutation: { isPending: false, isError: false },
    ...overrides,
  };
}

function activeRuntime(overrides: Record<string, unknown> = {}) {
  return runtime({
    activeProject,
    activeSession,
    chatDisabled: false,
    chatDisabledReason: null,
    ...overrides,
  });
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

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((promiseResolve, promiseReject) => {
    resolve = promiseResolve;
    reject = promiseReject;
  });
  return { promise, resolve, reject };
}

describe('ProjectAppShell', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useSystemHealth).mockReturnValue({
      data: healthSnapshot('off', 'off'),
      isError: false,
    } as never);
    vi.mocked(useProgressivePlanMap).mockReturnValue({
      nodes: [],
      expand: vi.fn(),
      overviewQuery: { isLoading: false, isError: false },
      changesQuery: { isLoading: false, isError: false },
      changeSeq: 0,
    } as never);
    vi.mocked(useProjectMapLayers).mockReturnValue({
      entities: [],
      entitiesTruncated: false,
      relations: [],
      activeAnnotations: [],
      blindSpots: [],
      debtNodes: [],
      pendingArbitration: [],
      renderLimit: 200,
      setRenderLimit: vi.fn(),
      entitiesQuery: { isLoading: false, isError: false },
    } as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(scanJob('completed')) as never);
  });

  it('starts project-less and blocks conversation input', () => {
    vi.mocked(useProjectRuntime).mockReturnValue(runtime() as never);
    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByText('Open a project to begin')).not.toBeNull();
    expect(screen.getByRole('textbox')).toHaveProperty('disabled', true);
  });

  it('offers a new conversation after a project is selected', () => {
    const createSession = vi.fn();
    vi.mocked(useProjectRuntime).mockReturnValue(runtime({
      activeProject,
      createSession,
      chatDisabledReason: 'Start a new conversation to chat',
    }) as never);
    render(<ProjectAppShell />, { wrapper });

    fireEvent.click(screen.getByRole('button', { name: 'New conversation' }));
    expect(createSession).toHaveBeenCalledOnce();
  });

  it('never starts scanning when a project opens and starts only from the explicit user button', () => {
    const start = vi.fn().mockResolvedValue(scanJob('queued'));
    const gatedProject = {
      ...activeProject,
      scan_status: 'not_scanned' as const,
      can_chat: false,
      can_edit_plan: false,
      readiness_reason: 'scan_required',
    };
    vi.mocked(useProjectRuntime).mockReturnValue(runtime({ activeProject: gatedProject }) as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(null, { start }) as never);

    render(<ProjectAppShell />, { wrapper });

    expect(start).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'New conversation' })).toHaveProperty('disabled', true);
    expect(screen.getByRole('textbox')).toHaveProperty('disabled', true);
    fireEvent.click(screen.getByRole('button', { name: '开始扫描' }));
    expect(start).toHaveBeenCalledOnce();
  });

  it('requires an explicit rescan when a stale project retains an old completed job', () => {
    const start = vi.fn().mockResolvedValue(scanJob('queued'));
    const staleProject = {
      ...activeProject,
      scan_status: 'stale' as const,
      can_chat: false,
      can_edit_plan: false,
      readiness_reason: 'project_changed',
    };
    vi.mocked(useProjectRuntime).mockReturnValue(runtime({ activeProject: staleProject }) as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(scanJob('completed'), { start }) as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByTestId('scan-status').textContent).toContain('项目地图需要重新扫描');
    expect(screen.getByRole('button', { name: 'New conversation' })).toHaveProperty('disabled', true);
    expect(screen.getByRole('textbox')).toHaveProperty('disabled', true);
    fireEvent.click(screen.getByRole('button', { name: '开始扫描' }));
    expect(start).toHaveBeenCalledOnce();
  });

  it('offers an explicit reload action when the latest scan state cannot be read', () => {
    const reload = vi.fn().mockResolvedValue(null);
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime() as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(null, {
      reload,
      latestQuery: { isLoading: false, isError: true },
    }) as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByTestId('scan-status').textContent).toContain('无法读取扫描状态');
    fireEvent.click(screen.getByRole('button', { name: '重新读取' }));
    expect(reload).toHaveBeenCalledOnce();
  });

  it.each([
    [scanJob('queued'), '扫描已排队', '取消扫描'],
    [scanJob('running'), '正在扫描', '取消扫描'],
    [scanJob('cancelling', { cancel_requested_at: '2026-08-02T00:00:03Z' }), '正在取消扫描', '正在取消'],
    [scanJob('failed', { error_code: 'structure_scan_failed', retryable: true }), '扫描失败', '重新扫描'],
    [scanJob('cancelled', { retryable: true }), '扫描已取消', '重新扫描'],
    [scanJob('interrupted', { recovery_reason: 'service_restarted', retryable: true }), '扫描因服务重启中断', '重新扫描'],
  ] as const)('renders persisted scan state %s with its user action', (snapshot, label, action) => {
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime() as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(snapshot) as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByTestId('scan-status').textContent).toContain(label);
    expect(screen.getByRole('button', { name: action })).not.toBeNull();
  });

  it('routes scan cancel and retry separately from chat turn actions', () => {
    const cancelScan = vi.fn().mockResolvedValue(scanJob('cancelling'));
    const retryScan = vi.fn().mockResolvedValue(scanJob('queued', { job_id: 'scan-2' }));
    const cancelTurn = vi.fn();
    const retryTurn = vi.fn();
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({ cancelTurn, retryTurn }) as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(scanJob('running'), { cancel: cancelScan }) as never);
    const { rerender } = render(<ProjectAppShell />, { wrapper });

    fireEvent.click(screen.getByRole('button', { name: '取消扫描' }));
    expect(cancelScan).toHaveBeenCalledOnce();
    expect(cancelTurn).not.toHaveBeenCalled();

    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(
      scanJob('failed', { retryable: true }),
      { retry: retryScan },
    ) as never);
    rerender(<ProjectAppShell />);
    fireEvent.click(screen.getByRole('button', { name: '重新扫描' }));
    expect(retryScan).toHaveBeenCalledOnce();
    expect(retryTurn).not.toHaveBeenCalled();
  });

  it.each([
    [scanJob('completed', { entity_count: 0 }), '扫描完成，项目为空'],
    [scanJob('completed', { entity_count: 18 }), '扫描完成，可以聊天'],
  ] as const)('shows successful terminal scan feedback and enables chat: %s', (snapshot, label) => {
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime() as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(snapshot) as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByTestId('scan-status').textContent).toContain(label);
    expect(screen.getByRole('button', { name: 'New conversation' })).toHaveProperty('disabled', false);
    expect(screen.getByRole('textbox')).toHaveProperty('disabled', false);
  });

  it('keeps chat disabled when a completed scan still needs user arbitration', () => {
    const gatedProject = {
      ...activeProject,
      scan_status: 'needs_arbitration' as const,
      can_chat: false,
      can_edit_plan: false,
      readiness_reason: 'pending_user_decision',
    };
    const snapshot = scanJob('completed', { scan_status: 'needs_arbitration' });
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({
      activeProject: gatedProject,
      chatDisabled: true,
      chatDisabledReason: 'pending_user_decision',
    }) as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(snapshot) as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByTestId('scan-status').textContent).toContain('扫描完成，等待确认');
    expect(screen.getByRole('button', { name: 'New conversation' })).toHaveProperty('disabled', true);
    expect(screen.getByRole('textbox')).toHaveProperty('disabled', true);
  });

  it('shows scan failure instead of presenting an unscanned map as an empty successful project', () => {
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({
      chatDisabled: true,
      chatDisabledReason: 'scan_failed',
    }) as never);
    vi.mocked(useProjectScanJob).mockReturnValue(scanRuntime(
      scanJob('failed', { retryable: true }),
    ) as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByTestId('scan-status').textContent).toContain('扫描失败');
    expect(screen.queryByText('This project map is empty')).toBeNull();
  });

  it.each([
    [healthSnapshot('off', 'off'), '可观测性已关闭'],
    [healthSnapshot('local_langfuse', 'ready'), '本地追踪正常'],
    [healthSnapshot('local_langfuse', 'degraded', 7), '本地追踪已降级（待发送 7）'],
  ] as const)('renders the stable observability health badge', (health, label) => {
    vi.mocked(useProjectRuntime).mockReturnValue(runtime() as never);
    vi.mocked(useSystemHealth).mockReturnValue({ data: health, isError: false } as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByRole('status').textContent).toBe(label);
    expect(document.body.textContent).not.toContain('observability_export_failed');
  });

  it('hides raw health query errors behind the degraded user label', () => {
    vi.mocked(useProjectRuntime).mockReturnValue(runtime() as never);
    vi.mocked(useSystemHealth).mockReturnValue({
      data: undefined,
      isError: true,
      error: new Error('http://localhost:3000 Authorization sk-health-secret'),
    } as never);

    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByRole('status').textContent).toBe('本地追踪已降级');
    expect(document.body.textContent).not.toContain('localhost');
    expect(document.body.textContent).not.toContain('sk-health-secret');
  });

  it.each([
    ['Enter execution', 'executing'],
    ['Enter mapping', 'mapping'],
    ['Enter sidecar', 'sidecar'],
  ] as const)('confirms the user-owned %s role transition', (button, role) => {
    const changeRole = vi.fn();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({ changeRole }) as never);
    render(<ProjectAppShell />, { wrapper });

    fireEvent.click(screen.getByRole('button', { name: button }));
    expect(changeRole).toHaveBeenCalledWith(role, true);
  });

  it.each([
    ['queued', '已排队'],
    ['running', '处理中'],
    ['retrying', '正在重试'],
    ['waiting_child', '等待子任务'],
    ['completed', '已完成'],
    ['blocked', '已阻塞'],
    ['failed', '处理失败'],
    ['interrupted', '已中断'],
    ['cancelled', '已取消'],
  ] as const)('renders the %s state as user-visible UI', (status, label) => {
    const snapshot = turn(status);
    const active = ['queued', 'running', 'retrying', 'waiting_child'].includes(status) ? snapshot : null;
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({
      latestTurn: snapshot,
      activeTurn: active,
      chatDisabled: active !== null,
    }) as never);
    render(<ProjectAppShell />, { wrapper });

    const notice = document.querySelector(`[data-turn-status="${status}"]`);
    expect(notice).not.toBeNull();
    expect(notice?.textContent).toContain(label);
  });

  it('keeps the matching draft until the 202 snapshot is accepted, then clears it', async () => {
    const pending = deferred<Turn>();
    const submitTurn = vi.fn(() => pending.promise);
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({ submitTurn }) as never);
    render(<ProjectAppShell />, { wrapper });
    const textbox = screen.getByRole('textbox') as HTMLInputElement;
    fireEvent.change(textbox, { target: { value: 'continue planning' } });

    fireEvent.submit(textbox.closest('form')!);
    expect(submitTurn).toHaveBeenCalledWith('continue planning', undefined);
    expect(textbox.value).toBe('continue planning');

    await act(async () => {
      pending.resolve(turn('queued'));
      await pending.promise;
    });
    expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('');
  });

  it('preserves a newer draft when an earlier accepted POST resolves late', async () => {
    const pending = deferred<Turn>();
    const submitTurn = vi.fn(() => pending.promise);
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({ submitTurn }) as never);
    render(<ProjectAppShell />, { wrapper });
    const textbox = screen.getByRole('textbox') as HTMLInputElement;
    fireEvent.change(textbox, { target: { value: 'first submission' } });
    fireEvent.submit(textbox.closest('form')!);
    fireEvent.change(textbox, { target: { value: 'newer draft' } });

    await act(async () => {
      pending.resolve(turn('queued'));
      await pending.promise;
    });
    expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('newer draft');
  });

  it('preserves the draft and selected session when an old-session POST resolves late', async () => {
    const pending = deferred<Turn>();
    const submitTurn = vi.fn(() => pending.promise);
    let currentRuntime = activeRuntime({ submitTurn });
    vi.mocked(useProjectRuntime).mockImplementation(() => currentRuntime as never);
    const { rerender } = render(<ProjectAppShell />, { wrapper });
    const textbox = screen.getByRole('textbox') as HTMLInputElement;
    fireEvent.change(textbox, { target: { value: 'old session draft' } });
    fireEvent.submit(textbox.closest('form')!);

    currentRuntime = activeRuntime({
      submitTurn,
      activeSession: { ...activeSession, id: 'session-2' },
    });
    rerender(<ProjectAppShell />);
    await act(async () => {
      pending.resolve(turn('queued'));
      await pending.promise;
    });

    expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('old session draft');
  });

  it('keeps a rejected draft and renders only a sanitized API error', async () => {
    const error = new ApiError(
      'Authorization: Bearer sk-submit-secret',
      'upstream_provider_error',
      503,
      { upstream_status: 503, retryable: true, attempts: 3, body: 'raw-submit-body' },
    );
    let currentRuntime: Record<string, unknown>;
    const submitTurn = vi.fn(async () => {
      currentRuntime = activeRuntime({ submitTurn, submitError: error });
      throw error;
    });
    currentRuntime = activeRuntime({ submitTurn });
    vi.mocked(useProjectRuntime).mockImplementation(() => currentRuntime as never);
    const { rerender } = render(<ProjectAppShell />, { wrapper });
    const textbox = screen.getByRole('textbox') as HTMLInputElement;
    fireEvent.change(textbox, { target: { value: 'keep this draft' } });
    fireEvent.submit(textbox.closest('form')!);

    await waitFor(() => expect(submitTurn).toHaveBeenCalledOnce());
    rerender(<ProjectAppShell />);
    const alert = screen.getByRole('alert');
    expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('keep this draft');
    expect(alert.textContent).toContain('服务暂时不可用');
    expect(document.body.textContent).not.toContain('sk-submit-secret');
    expect(document.body.textContent).not.toContain('raw-submit-body');
  });

  it('uses cancel for an active snapshot and retry for a terminal snapshot', () => {
    const running = turn('running');
    const cancelTurn = vi.fn().mockResolvedValue(turn('cancelled'));
    const retryTurn = vi.fn().mockResolvedValue(turn('queued', { turn_id: 'turn-2' }));
    let currentRuntime = activeRuntime({ latestTurn: running, activeTurn: running, cancelTurn, retryTurn });
    vi.mocked(useProjectRuntime).mockImplementation(() => currentRuntime as never);
    const { rerender } = render(<ProjectAppShell />, { wrapper });

    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(cancelTurn).toHaveBeenCalledWith('turn-1');

    const interrupted = turn('interrupted');
    currentRuntime = activeRuntime({ latestTurn: interrupted, activeTurn: null, cancelTurn, retryTurn });
    rerender(<ProjectAppShell />);
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(retryTurn).toHaveBeenCalledWith(interrupted);
  });

  it('never renders a raw terminal error summary', () => {
    const failed = turn('failed', {
      error_code: 'unrecognized_provider_failure',
      error_summary: 'Authorization: Bearer sk-terminal-secret raw-provider-body',
    });
    vi.mocked(useProjectRuntime).mockReturnValue(activeRuntime({ latestTurn: failed }) as never);
    render(<ProjectAppShell />, { wrapper });

    expect(screen.getByText('本次处理未能完成，可以稍后重试。')).not.toBeNull();
    expect(document.body.textContent).not.toContain('sk-terminal-secret');
    expect(document.body.textContent).not.toContain('raw-provider-body');
  });
});
