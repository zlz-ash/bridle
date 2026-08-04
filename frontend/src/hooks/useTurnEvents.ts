import { useEffect, useRef } from 'react';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { projectSessionsApi } from '../api/endpoints';
import { TERMINAL_TURN_STATUSES, type Turn } from '../api/types';

const TURN_EVENTS_URL = '/api/v1/events?types=turn.updated';

export const turnQueryKeys = {
  list: (projectId: string, sessionId: string) => ['session-turns', projectId, sessionId] as const,
  detail: (projectId: string, sessionId: string, turnId: string) => (
    ['turn', projectId, sessionId, turnId] as const
  ),
  detailPrefix: (projectId: string, sessionId: string) => ['turn', projectId, sessionId] as const,
};

type TurnEventPayload = {
  turn_id: string;
  session_id: string;
  status: string;
  version: number;
};

type TurnClientLog = {
  action: string;
  status: 'started' | 'completed' | 'failed' | 'ignored';
  projectId: string;
  sessionId: string;
  turnId?: string;
  turnStatus?: string;
  version?: number;
  reason?: string;
  durationMs?: number;
};

/** Emit bounded client lifecycle facts without message, key, or provider response content. */
export function logTurnClientEvent(event: TurnClientLog): void {
  console.info('[turn-client]', event);
}

export function mergeTurnSnapshot(current: Turn | undefined, incoming: Turn): Turn {
  if (!current || incoming.version > current.version) return incoming;
  if (incoming.version < current.version) return current;
  return TERMINAL_TURN_STATUSES.has(current.status) ? current : incoming;
}

export function mergeTurn(turns: Turn[] | undefined, turn: Turn): Turn[] {
  if (!turns) return [turn];
  const index = turns.findIndex((item) => item.turn_id === turn.turn_id);
  if (index < 0) return [turn, ...turns];
  const current = turns[index];
  const merged = mergeTurnSnapshot(current, turn);
  if (merged === current) return turns;
  const next = [...turns];
  next[index] = merged;
  return next;
}

function compareDescending(left: string, right: string): number {
  if (left === right) return 0;
  return left > right ? -1 : 1;
}

function compareTurnRecency(left: Turn, right: Turn): number {
  return compareDescending(left.created_at, right.created_at)
    || compareDescending(left.queued_at, right.queued_at)
    || compareDescending(left.turn_id, right.turn_id);
}

export function mergeTurnList(current: Turn[] | undefined, incoming: Turn[]): Turn[] {
  const currentById = new Map<string, Turn>();
  for (const turn of current ?? []) {
    currentById.set(turn.turn_id, mergeTurnSnapshot(currentById.get(turn.turn_id), turn));
  }

  const incomingIndexById = new Map<string, number>();
  const ordered: Turn[] = [];
  for (const turn of incoming) {
    const merged = mergeTurnSnapshot(currentById.get(turn.turn_id), turn);
    const existingIndex = incomingIndexById.get(turn.turn_id);
    if (existingIndex === undefined) {
      incomingIndexById.set(turn.turn_id, ordered.length);
      ordered.push(merged);
    } else {
      ordered[existingIndex] = mergeTurnSnapshot(ordered[existingIndex], merged);
    }
  }

  const currentOnly = [...currentById.values()]
    .filter((turn) => !incomingIndexById.has(turn.turn_id))
    .sort(compareTurnRecency);
  for (const turn of currentOnly) {
    const insertionIndex = ordered.findIndex((item) => compareTurnRecency(turn, item) < 0);
    if (insertionIndex < 0) ordered.push(turn);
    else ordered.splice(insertionIndex, 0, turn);
  }
  return ordered;
}

export function mergeTurnCaches(
  queryClient: QueryClient,
  projectId: string,
  sessionId: string,
  incoming: Turn,
): Turn {
  const listed = queryClient
    .getQueryData<Turn[]>(turnQueryKeys.list(projectId, sessionId))
    ?.find((turn) => turn.turn_id === incoming.turn_id);
  const detailed = queryClient.getQueryData<Turn>(
    turnQueryKeys.detail(projectId, sessionId, incoming.turn_id),
  );
  return mergeTurnSnapshot(detailed, mergeTurnSnapshot(listed, incoming));
}

function isTurnPayload(value: unknown): value is TurnEventPayload {
  if (!value || typeof value !== 'object') return false;
  const payload = value as Record<string, unknown>;
  return typeof payload.turn_id === 'string'
    && typeof payload.session_id === 'string'
    && typeof payload.status === 'string'
    && typeof payload.version === 'number'
    && Number.isInteger(payload.version);
}

async function fetchTurnDetail(
  queryClient: QueryClient,
  projectId: string,
  sessionId: string,
  turnId: string,
): Promise<Turn> {
  return queryClient.fetchQuery({
    queryKey: turnQueryKeys.detail(projectId, sessionId, turnId),
    queryFn: async ({ signal }) => {
      const turn = await projectSessionsApi.getTurn(turnId, signal);
      if (turn.project_id !== projectId || turn.session_id !== sessionId) {
        throw new Error('Turn detail scope mismatch');
      }
      return mergeTurnCaches(queryClient, projectId, sessionId, turn);
    },
    staleTime: 0,
    structuralSharing: (current, incoming) => mergeTurnSnapshot(
      current as Turn | undefined,
      incoming as Turn,
    ),
  });
}

export type UseTurnEventsInput = {
  projectId: string | null;
  sessionId: string | null;
};

/** Subscribe once per active session; notifications only schedule authoritative HTTP reconciliation. */
export function useTurnEvents({ projectId, sessionId }: UseTurnEventsInput): void {
  const queryClient = useQueryClient();
  const scopeRef = useRef({ projectId, sessionId });
  scopeRef.current = { projectId, sessionId };

  useEffect(() => {
    if (!projectId || !sessionId) return undefined;

    let disposed = false;
    let lastSeq: number | null = null;
    let connectionCount = 0;
    const scopeIsCurrent = () => !disposed
      && scopeRef.current.projectId === projectId
      && scopeRef.current.sessionId === sessionId;

    const reconcileTurn = async (turnId: string, reason: string) => {
      const startedAt = performance.now();
      logTurnClientEvent({ action: 'turn.reconcile_detail', status: 'started', projectId, sessionId, turnId, reason });
      try {
        const turn = await fetchTurnDetail(queryClient, projectId, sessionId, turnId);
        if (!scopeIsCurrent() || turn.session_id !== sessionId || turn.project_id !== projectId) {
          logTurnClientEvent({ action: 'turn.reconcile_detail', status: 'ignored', projectId, sessionId, turnId, reason: 'scope_changed' });
          return;
        }
        queryClient.setQueryData<Turn[]>(
          turnQueryKeys.list(projectId, sessionId),
          (turns) => mergeTurn(turns, turn),
        );
        logTurnClientEvent({
          action: 'turn.reconcile_detail', status: 'completed', projectId, sessionId,
          turnId, turnStatus: turn.status, version: turn.version,
          durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
        });
      } catch (error) {
        if (!disposed) {
          logTurnClientEvent({
            action: 'turn.reconcile_detail', status: 'failed', projectId, sessionId, turnId,
            reason: error instanceof Error ? error.name : 'unknown_error',
            durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
          });
        }
      }
    };

    const reconcileAll = async (reason: string) => {
      const startedAt = performance.now();
      logTurnClientEvent({ action: 'turn.reconcile_list', status: 'started', projectId, sessionId, reason });
      try {
        const turns = await queryClient.fetchQuery({
          queryKey: turnQueryKeys.list(projectId, sessionId),
          queryFn: async ({ signal }) => {
            const turns = await projectSessionsApi.listTurns(sessionId, signal);
            if (turns.some((turn) => turn.project_id !== projectId || turn.session_id !== sessionId)) {
              throw new Error('Turn list scope mismatch');
            }
            return turns;
          },
          staleTime: 0,
          structuralSharing: (current, incoming) => mergeTurnList(
            current as Turn[] | undefined,
            incoming as Turn[],
          ),
        });
        if (!scopeIsCurrent()) {
          logTurnClientEvent({ action: 'turn.reconcile_list', status: 'ignored', projectId, sessionId, reason: 'scope_changed' });
          return;
        }
        logTurnClientEvent({
          action: 'turn.reconcile_list', status: 'completed', projectId, sessionId, reason,
          durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
        });
        if (turns[0]) await reconcileTurn(turns[0].turn_id, `${reason}_latest`);
      } catch (error) {
        if (!disposed) {
          logTurnClientEvent({
            action: 'turn.reconcile_list', status: 'failed', projectId, sessionId,
            reason: error instanceof Error ? error.name : 'unknown_error',
            durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
          });
        }
      }
    };

    const onTurnUpdated = (rawEvent: Event) => {
      const event = rawEvent as MessageEvent<string>;
      const seq = Number(event.lastEventId);
      let payload: unknown;
      try {
        payload = JSON.parse(event.data);
      } catch {
        void reconcileAll('malformed_event');
        return;
      }
      if (!Number.isSafeInteger(seq) || seq <= 0 || !isTurnPayload(payload)) {
        void reconcileAll('invalid_event');
        return;
      }
      const hasGap = lastSeq !== null && (seq <= lastSeq || seq !== lastSeq + 1);
      lastSeq = seq;
      if (hasGap) {
        void reconcileAll('sequence_gap');
        return;
      }
      if (payload.session_id !== sessionId) {
        logTurnClientEvent({
          action: 'turn.notification', status: 'ignored', projectId, sessionId,
          turnId: payload.turn_id, reason: 'different_session',
        });
        return;
      }
      logTurnClientEvent({
        action: 'turn.notification', status: 'completed', projectId, sessionId,
        turnId: payload.turn_id, turnStatus: payload.status, version: payload.version,
      });
      void reconcileTurn(payload.turn_id, 'notification');
    };

    if (typeof EventSource === 'undefined') {
      logTurnClientEvent({
        action: 'turn.events', status: 'failed', projectId, sessionId,
        reason: 'event_source_unavailable',
      });
      void reconcileAll('event_source_unavailable');
      return () => {
        disposed = true;
        void queryClient.cancelQueries({ queryKey: turnQueryKeys.list(projectId, sessionId), exact: true });
        void queryClient.cancelQueries({ queryKey: turnQueryKeys.detailPrefix(projectId, sessionId) });
      };
    }

    logTurnClientEvent({ action: 'turn.events', status: 'started', projectId, sessionId, reason: 'connecting' });
    const source = new EventSource(TURN_EVENTS_URL);
    source.addEventListener('turn.updated', onTurnUpdated);
    source.onopen = () => {
      connectionCount += 1;
      logTurnClientEvent({
        action: 'turn.events', status: 'completed', projectId, sessionId,
        reason: connectionCount === 1 ? 'connected' : 'reconnected',
      });
      void reconcileAll(connectionCount === 1 ? 'connected' : 'reconnected');
    };
    source.onerror = () => {
      logTurnClientEvent({ action: 'turn.events', status: 'failed', projectId, sessionId, reason: 'connection_error' });
      void reconcileAll('connection_error');
    };

    return () => {
      disposed = true;
      source.removeEventListener('turn.updated', onTurnUpdated);
      source.close();
      void queryClient.cancelQueries({ queryKey: turnQueryKeys.list(projectId, sessionId), exact: true });
      void queryClient.cancelQueries({ queryKey: turnQueryKeys.detailPrefix(projectId, sessionId) });
      logTurnClientEvent({ action: 'turn.events', status: 'completed', projectId, sessionId, reason: 'closed' });
    };
  }, [projectId, queryClient, sessionId]);
}
