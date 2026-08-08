import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { projectSessionsApi } from '../../api/endpoints';
import type { Turn, TurnStatus } from '../../api/types';
import { turnQueryKeys, useTurnEvents } from '../useTurnEvents';

vi.mock('../../api/endpoints', () => ({
  projectSessionsApi: {
    getTurn: vi.fn(),
    listTurns: vi.fn(),
  },
}));

type EventHandler = (event: MessageEvent<string>) => void;

class FakeEventSource {
  static instances: FakeEventSource[] = [];

  readonly url: string;
  readonly listeners = new Map<string, Set<EventHandler>>();
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closed = false;

  constructor(url: string | URL) {
    this.url = String(url);
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
    const listeners = this.listeners.get(type) ?? new Set<EventHandler>();
    listeners.add(listener as EventHandler);
    this.listeners.set(type, listeners);
  }

  removeEventListener(type: string, listener: EventListenerOrEventListenerObject): void {
    this.listeners.get(type)?.delete(listener as EventHandler);
  }

  close(): void {
    this.closed = true;
  }

  open(): void {
    this.onopen?.(new Event('open'));
  }

  fail(): void {
    this.onerror?.(new Event('error'));
  }

  emit(type: string, data: string, lastEventId: string): void {
    const event = new MessageEvent(type, { data, lastEventId });
    for (const listener of this.listeners.get(type) ?? []) listener(event);
  }
}

function wrapper(client: QueryClient) {
  return function Provider({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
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

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((promiseResolve) => {
    resolve = promiseResolve;
  });
  return { promise, resolve };
}

describe('useTurnEvents', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    FakeEventSource.instances = [];
    Object.defineProperty(globalThis, 'EventSource', {
      configurable: true,
      writable: true,
      value: FakeEventSource,
    });
  });

  it('uses connection/list as recovery and treats turn.updated as a GET-only notification', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    vi.mocked(projectSessionsApi.listTurns).mockResolvedValue([turn('queued')]);
    vi.mocked(projectSessionsApi.getTurn)
      .mockResolvedValueOnce(turn('running', { version: 2 }))
      .mockResolvedValueOnce(turn('completed', { version: 3 }));

    renderHook(
      () => useTurnEvents({ projectId: 'project-1', sessionId: 'session-1' }),
      { wrapper: wrapper(client) },
    );
    const source = FakeEventSource.instances[0];
    expect(source.url).toBe('/api/v1/events?types=turn.updated');

    act(() => source.open());
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledWith('session-1', expect.anything()));
    await waitFor(() => expect(projectSessionsApi.getTurn).toHaveBeenCalledWith('turn-1', expect.anything()));

    act(() => {
      source.emit('turn.updated', JSON.stringify({
        turn_id: 'turn-1', session_id: 'session-1', status: 'completed', version: 3,
      }), '10');
    });

    await waitFor(() => expect(projectSessionsApi.getTurn).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(
      client.getQueryData<Turn>(turnQueryKeys.detail('project-1', 'session-1', 'turn-1'))?.status,
    ).toBe('completed'));
  });

  it('falls back to authoritative list/get on a sequence gap, reconnect, and malformed payload', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    vi.mocked(projectSessionsApi.listTurns).mockResolvedValue([turn('running')]);
    vi.mocked(projectSessionsApi.getTurn).mockResolvedValue(turn('running'));

    renderHook(
      () => useTurnEvents({ projectId: 'project-1', sessionId: 'session-1' }),
      { wrapper: wrapper(client) },
    );
    const source = FakeEventSource.instances[0];
    act(() => source.open());
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledTimes(1));

    act(() => source.emit('turn.updated', JSON.stringify({
      turn_id: 'turn-1', session_id: 'session-1', status: 'running', version: 2,
    }), '20'));
    await waitFor(() => expect(projectSessionsApi.getTurn).toHaveBeenCalledTimes(2));

    act(() => source.emit('turn.updated', JSON.stringify({
      turn_id: 'turn-1', session_id: 'session-1', status: 'running', version: 3,
    }), '22'));
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledTimes(2));

    act(() => source.emit('turn.updated', '{not-json', '23'));
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledTimes(3));

    act(() => source.open());
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledTimes(4));
  });

  it('does not let a delayed same-version detail response regress a completed list snapshot', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const completed = turn('completed', { version: 4, finished_at: '2026-08-01T00:00:04Z' });
    const staleDetail = deferred<Turn>();
    client.setQueryData(turnQueryKeys.list('project-1', 'session-1'), [completed]);
    vi.mocked(projectSessionsApi.getTurn).mockReturnValue(staleDetail.promise);

    renderHook(
      () => useTurnEvents({ projectId: 'project-1', sessionId: 'session-1' }),
      { wrapper: wrapper(client) },
    );
    const source = FakeEventSource.instances[0];
    act(() => source.emit('turn.updated', JSON.stringify({
      turn_id: 'turn-1', session_id: 'session-1', status: 'running', version: 4,
    }), '1'));
    await waitFor(() => expect(projectSessionsApi.getTurn).toHaveBeenCalledTimes(1));

    await act(async () => {
      staleDetail.resolve(turn('running', { version: 4 }));
      await staleDetail.promise;
    });

    expect(client.getQueryData<Turn[]>(turnQueryKeys.list('project-1', 'session-1'))?.[0])
      .toEqual(completed);
  });

  it('does not let delayed stale list and detail responses replace a newer terminal cache', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const completed = turn('completed', { version: 5, finished_at: '2026-08-01T00:00:05Z' });
    const staleList = deferred<Turn[]>();
    client.setQueryData(turnQueryKeys.list('project-1', 'session-1'), [completed]);
    vi.mocked(projectSessionsApi.listTurns).mockReturnValue(staleList.promise);
    vi.mocked(projectSessionsApi.getTurn).mockResolvedValue(turn('running', { version: 2 }));

    renderHook(
      () => useTurnEvents({ projectId: 'project-1', sessionId: 'session-1' }),
      { wrapper: wrapper(client) },
    );
    const source = FakeEventSource.instances[0];
    act(() => source.open());
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledTimes(1));

    await act(async () => {
      staleList.resolve([turn('running', { version: 2 })]);
      await staleList.promise;
    });
    await waitFor(() => expect(projectSessionsApi.getTurn).toHaveBeenCalledTimes(1));

    expect(client.getQueryData<Turn[]>(turnQueryKeys.list('project-1', 'session-1'))?.[0])
      .toEqual(completed);
  });

  it('closes the old source and isolates a delayed GET after project and session switch', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let resolveOld!: (value: Turn) => void;
    const oldDetail = new Promise<Turn>((resolve) => { resolveOld = resolve; });
    vi.mocked(projectSessionsApi.listTurns).mockImplementation(async (sessionId) => (
      sessionId === 'session-1'
        ? [turn('running')]
        : [turn('queued', { turn_id: 'turn-2', session_id: 'session-2', project_id: 'project-2' })]
    ));
    vi.mocked(projectSessionsApi.getTurn).mockImplementation((turnId) => (
      turnId === 'turn-1'
        ? oldDetail
        : Promise.resolve(turn('queued', {
          turn_id: 'turn-2', session_id: 'session-2', project_id: 'project-2',
        }))
    ));

    const { rerender } = renderHook(
      ({ projectId, sessionId }) => useTurnEvents({ projectId, sessionId }),
      {
        initialProps: { projectId: 'project-1', sessionId: 'session-1' },
        wrapper: wrapper(client),
      },
    );
    const oldSource = FakeEventSource.instances[0];
    act(() => oldSource.emit('turn.updated', JSON.stringify({
      turn_id: 'turn-1', session_id: 'session-1', status: 'running', version: 2,
    }), '1'));

    rerender({ projectId: 'project-2', sessionId: 'session-2' });
    expect(oldSource.closed).toBe(true);
    const newSource = FakeEventSource.instances[1];
    act(() => newSource.open());
    await waitFor(() => expect(projectSessionsApi.listTurns).toHaveBeenCalledWith('session-2', expect.anything()));

    act(() => resolveOld(turn('completed', { version: 99 })));
    await act(async () => { await oldDetail; });

    expect(client.getQueryData<Turn[]>(turnQueryKeys.list('project-2', 'session-2')))
      .toEqual([turn('queued', {
        turn_id: 'turn-2', session_id: 'session-2', project_id: 'project-2',
      })]);
    expect(client.getQueryData<Turn>(turnQueryKeys.detail('project-2', 'session-2', 'turn-1')))
      .toBeUndefined();
  });
});
