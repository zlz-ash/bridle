import { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { projectMapApi, projectSessionsApi, projectsApi } from '../api/endpoints';
import { parseApiError, type ApiError } from '../api/client';
import {
  TERMINAL_TURN_STATUSES,
  type PlanMapNode,
  type ProjectRead,
  type ProjectSession,
  type Turn,
} from '../api/types';
import {
  logTurnClientEvent,
  mergeTurn,
  mergeTurnCaches,
  mergeTurnList,
  mergeTurnSnapshot,
  turnQueryKeys,
  useTurnEvents,
} from './useTurnEvents';
import { fetchAllPages } from './projectMapPaging';

type SubmitTurnVariables = {
  projectId: string;
  sessionId: string;
  content: string;
  nodeId?: string;
  idempotencyKey: string;
};

type CancelTurnVariables = {
  projectId: string;
  sessionId: string;
  turnId: string;
};

type SubmitUiState = {
  scope: string | null;
  pendingToken: number | null;
  error: ApiError | null;
};

const LAST_SESSION_STORAGE_KEY = 'bridle:last-session-by-project:v1';

function readRememberedSessionId(projectId: string): string | null {
  logTurnClientEvent({
    action: 'session.preference.read',
    status: 'started',
    projectId,
    sessionId: '',
  });
  try {
    const raw = globalThis.localStorage.getItem(LAST_SESSION_STORAGE_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    const sessionId = parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)[projectId]
      : null;
    const remembered = typeof sessionId === 'string' && sessionId.length > 0 ? sessionId : null;
    logTurnClientEvent({
      action: 'session.preference.read',
      status: 'completed',
      projectId,
      sessionId: remembered ?? '',
      reason: remembered ? 'found' : 'not_set',
    });
    return remembered;
  } catch {
    logTurnClientEvent({
      action: 'session.preference.read',
      status: 'failed',
      projectId,
      sessionId: '',
      reason: 'storage_unavailable',
    });
    return null;
  }
}

function rememberSession(projectId: string, sessionId: string): void {
  logTurnClientEvent({
    action: 'session.preference.write',
    status: 'started',
    projectId,
    sessionId,
  });
  try {
    const raw = globalThis.localStorage.getItem(LAST_SESSION_STORAGE_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    const preferences = parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)
      ? { ...(parsed as Record<string, unknown>) }
      : {};
    preferences[projectId] = sessionId;
    globalThis.localStorage.setItem(LAST_SESSION_STORAGE_KEY, JSON.stringify(preferences));
    logTurnClientEvent({
      action: 'session.preference.write',
      status: 'completed',
      projectId,
      sessionId,
    });
  } catch {
    logTurnClientEvent({
      action: 'session.preference.write',
      status: 'failed',
      projectId,
      sessionId,
      reason: 'storage_unavailable',
    });
  }
}

function createIdempotencyKey(): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') return globalThis.crypto.randomUUID();
  return `turn-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

/** Own project/session selection; no input and output is the single persisted conversation runtime. */
export function useProjectRuntime() {
  const queryClient = useQueryClient();
  const [activeProjectSnapshot, setActiveProject] = useState<ProjectRead | null>(null);
  const [activeSession, setActiveSession] = useState<ProjectSession | null>(null);
  const submissionTokenRef = useRef(0);
  const projectsQuery = useQuery({
    queryKey: ['projects'],
    queryFn: projectsApi.list,
    retry: false,
  });
  const activeProject = activeProjectSnapshot === null
    ? null
    : projectsQuery.data?.projects.find((project) => project.id === activeProjectSnapshot.id)
      ?? activeProjectSnapshot;
  const activeProjectId = activeProject?.id ?? null;
  const activeSessionId = activeSession?.id ?? null;
  const activeScope = activeProjectId && activeSessionId ? `${activeProjectId}\u0000${activeSessionId}` : null;
  const activeScopeRef = useRef(activeScope);
  activeScopeRef.current = activeScope;
  const [submitUi, setSubmitUi] = useState<SubmitUiState>({
    scope: activeScope,
    pendingToken: null,
    error: null,
  });

  useTurnEvents({ projectId: activeProjectId, sessionId: activeSessionId });
  const sessionsQuery = useQuery({
    queryKey: ['project-sessions', activeProject?.id],
    queryFn: () => projectSessionsApi.list(activeProject!.id),
    enabled: activeProject !== null,
    retry: false,
  });
  useEffect(() => {
    if (!activeProjectId || !sessionsQuery.isSuccess) return;
    if (activeSession?.project_id === activeProjectId) return;

    const projectSessions = (sessionsQuery.data ?? []).filter(
      (session) => session.project_id === activeProjectId,
    );
    const rememberedSessionId = readRememberedSessionId(activeProjectId);
    const nextSession = projectSessions.find((session) => session.id === rememberedSessionId)
      ?? projectSessions[0]
      ?? null;
    setActiveSession(nextSession);
    if (nextSession && nextSession.id !== rememberedSessionId) {
      rememberSession(activeProjectId, nextSession.id);
    }
  }, [activeProjectId, activeSession, sessionsQuery.data, sessionsQuery.isSuccess]);
  const messagesQuery = useQuery({
    queryKey: ['project-messages', activeSessionId],
    queryFn: () => projectSessionsApi.messages(activeSession!.id),
    enabled: activeSession !== null,
    retry: false,
    refetchInterval: 3_000,
  });

  const turnsQuery = useQuery({
    queryKey: activeProjectId && activeSessionId
      ? turnQueryKeys.list(activeProjectId, activeSessionId)
      : ['session-turns', null, null],
    queryFn: async ({ signal }) => {
      const turns = await projectSessionsApi.listTurns(activeSessionId!, signal);
      if (turns.some((turn) => turn.project_id !== activeProjectId || turn.session_id !== activeSessionId)) {
        throw new Error('Turn list scope mismatch');
      }
      return turns;
    },
    enabled: activeProjectId !== null && activeSessionId !== null,
    retry: false,
    refetchInterval: (query) => (
      query.state.data?.some((turn) => !TERMINAL_TURN_STATUSES.has(turn.status)) ? 3_000 : false
    ),
    structuralSharing: (current, incoming) => mergeTurnList(
      current as Turn[] | undefined,
      incoming as Turn[],
    ),
  });
  const listedLatestTurn = turnsQuery.data?.[0] ?? null;
  const listedLatestTurnId = listedLatestTurn?.turn_id ?? null;
  const latestTurnQuery = useQuery({
    queryKey: activeProjectId && activeSessionId && listedLatestTurnId
      ? turnQueryKeys.detail(activeProjectId, activeSessionId, listedLatestTurnId)
      : ['turn', null, null, null],
    queryFn: async ({ signal }) => {
      const turn = await projectSessionsApi.getTurn(listedLatestTurnId!, signal);
      if (turn.project_id !== activeProjectId || turn.session_id !== activeSessionId) {
        throw new Error('Turn detail scope mismatch');
      }
      return mergeTurnCaches(queryClient, activeProjectId!, activeSessionId!, turn);
    },
    enabled: activeProjectId !== null && activeSessionId !== null && listedLatestTurnId !== null,
    retry: false,
    refetchInterval: (query) => (
      query.state.data && !TERMINAL_TURN_STATUSES.has(query.state.data.status) ? 1_500 : false
    ),
    structuralSharing: (current, incoming) => mergeTurnSnapshot(
      current as Turn | undefined,
      incoming as Turn,
    ),
  });
  const turns = useMemo(
    () => latestTurnQuery.data ? mergeTurn(turnsQuery.data, latestTurnQuery.data) : (turnsQuery.data ?? []),
    [latestTurnQuery.data, turnsQuery.data],
  );
  const latestTurn = turns[0] ?? null;
  const activeTurn = turns.find((turn) => !TERMINAL_TURN_STATUSES.has(turn.status)) ?? null;

  const openMutation = useMutation({
    mutationFn: projectsApi.open,
    onSuccess: (project) => {
      setActiveProject(project);
      setActiveSession(null);
      void queryClient.invalidateQueries({ queryKey: ['projects'] });
    },
  });
  const createSessionMutation = useMutation({
    mutationFn: () => projectSessionsApi.create(activeProject!.id),
    onSuccess: (session) => {
      setActiveSession(session);
      rememberSession(session.project_id, session.id);
      void queryClient.invalidateQueries({ queryKey: ['project-sessions', session.project_id] });
    },
  });
  const roleMutation = useMutation({
    mutationFn: ({ role, confirmed }: { role: ProjectSession['role']; confirmed: boolean }) =>
      projectSessionsApi.changeRole(activeSession!.id, role, confirmed),
    onSuccess: setActiveSession,
  });
  const submitMutation = useMutation<Turn, ApiError, SubmitTurnVariables>({
    mutationFn: async ({ projectId, sessionId, content, nodeId, idempotencyKey }) => {
      try {
        const turn = await projectSessionsApi.submitTurn(sessionId, {
          content,
          node_id: nodeId,
          idempotency_key: idempotencyKey,
        });
        if (turn.project_id !== projectId || turn.session_id !== sessionId) {
          throw new Error('Turn response scope mismatch');
        }
        return turn;
      } catch (error) {
        throw parseApiError(error);
      }
    },
    onSuccess: (turn, variables) => {
      queryClient.setQueryData<Turn>(
        turnQueryKeys.detail(variables.projectId, variables.sessionId, turn.turn_id),
        (current) => mergeTurnSnapshot(current, turn),
      );
      queryClient.setQueryData<Turn[]>(
        turnQueryKeys.list(variables.projectId, variables.sessionId),
        (current) => mergeTurn(current, turn),
      );
      void queryClient.invalidateQueries({ queryKey: ['project-messages', variables.sessionId] });
      void queryClient.invalidateQueries({
        queryKey: turnQueryKeys.list(variables.projectId, variables.sessionId),
        exact: true,
      });
    },
  });
  const cancelMutation = useMutation<Turn, ApiError, CancelTurnVariables>({
    mutationFn: async ({ projectId, sessionId, turnId }) => {
      try {
        const turn = await projectSessionsApi.cancelTurn(turnId);
        if (turn.project_id !== projectId || turn.session_id !== sessionId) {
          throw new Error('Turn cancellation scope mismatch');
        }
        return turn;
      } catch (error) {
        throw parseApiError(error);
      }
    },
    onSuccess: (turn, variables) => {
      queryClient.setQueryData<Turn>(
        turnQueryKeys.detail(variables.projectId, variables.sessionId, turn.turn_id),
        (current) => mergeTurnSnapshot(current, turn),
      );
      queryClient.setQueryData<Turn[]>(
        turnQueryKeys.list(variables.projectId, variables.sessionId),
        (current) => mergeTurn(current, turn),
      );
      void queryClient.invalidateQueries({
        queryKey: turnQueryKeys.list(variables.projectId, variables.sessionId),
        exact: true,
      });
    },
  });

  useEffect(() => {
    submissionTokenRef.current += 1;
    setSubmitUi({ scope: activeScope, pendingToken: null, error: null });
    submitMutation.reset();
    cancelMutation.reset();
  }, [activeScope]);

  /** Select registered history; project ID input exits with no implicit session selection. */
  const selectProject = (projectId: string) => {
    const project = projectsQuery.data?.projects.find((item) => item.id === projectId) ?? null;
    setActiveProject(project);
    setActiveSession(null);
  };
  /** Select one history item; session ID input exits as the active shared conversation. */
  const selectSession = (sessionId: string) => {
    const session = sessionsQuery.data?.find(
      (item) => item.id === sessionId && item.project_id === activeProjectId,
    ) ?? null;
    setActiveSession(session);
    if (session) rememberSession(session.project_id, session.id);
  };

  const openProject = (path: string) => {
    return openMutation.mutateAsync(path);
  };
  const createSession = () => {
    return createSessionMutation.mutateAsync();
  };

  const submitTurn = async (content: string, nodeId?: string): Promise<Turn> => {
    if (!activeProjectId || !activeSessionId || !activeScope) {
      const error = new Error('No active project session');
      throw parseApiError(error);
    }
    const token = ++submissionTokenRef.current;
    const startedAt = performance.now();
    setSubmitUi({ scope: activeScope, pendingToken: token, error: null });
    logTurnClientEvent({
      action: 'turn.submit', status: 'started',
      projectId: activeProjectId, sessionId: activeSessionId,
    });
    try {
      const turn = await submitMutation.mutateAsync({
        projectId: activeProjectId,
        sessionId: activeSessionId,
        content,
        nodeId,
        idempotencyKey: createIdempotencyKey(),
      });
      logTurnClientEvent({
        action: 'turn.submit', status: 'completed',
        projectId: activeProjectId, sessionId: activeSessionId,
        turnId: turn.turn_id, turnStatus: turn.status, version: turn.version,
        durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
      });
      return turn;
    } catch (error) {
      const apiError = error instanceof Error && 'code' in error
        ? error as ApiError
        : parseApiError(error);
      if (activeScopeRef.current === activeScope && submissionTokenRef.current === token) {
        setSubmitUi({ scope: activeScope, pendingToken: null, error: apiError });
      }
      logTurnClientEvent({
        action: 'turn.submit', status: 'failed',
        projectId: activeProjectId, sessionId: activeSessionId,
        reason: apiError.code,
        durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
      });
      throw apiError;
    } finally {
      if (activeScopeRef.current === activeScope && submissionTokenRef.current === token) {
        setSubmitUi((current) => ({ ...current, pendingToken: null }));
      }
    }
  };

  const cancelTurn = async (turnId: string): Promise<Turn> => {
    if (!activeProjectId || !activeSessionId) throw parseApiError(new Error('No active project session'));
    const startedAt = performance.now();
    logTurnClientEvent({
      action: 'turn.cancel', status: 'started',
      projectId: activeProjectId, sessionId: activeSessionId, turnId,
    });
    try {
      const turn = await cancelMutation.mutateAsync({
        projectId: activeProjectId,
        sessionId: activeSessionId,
        turnId,
      });
      logTurnClientEvent({
        action: 'turn.cancel', status: 'completed',
        projectId: activeProjectId, sessionId: activeSessionId,
        turnId, turnStatus: turn.status, version: turn.version,
        durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
      });
      return turn;
    } catch (error) {
      const apiError = error as ApiError;
      if (activeScopeRef.current === activeScope) {
        setSubmitUi({ scope: activeScope, pendingToken: null, error: apiError });
      }
      logTurnClientEvent({
        action: 'turn.cancel', status: 'failed',
        projectId: activeProjectId, sessionId: activeSessionId, turnId,
        reason: apiError.code,
        durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
      });
      throw apiError;
    }
  };

  const retryTurn = async (turn: Turn): Promise<Turn> => {
    const original = messagesQuery.data?.find((message) => message.id === turn.user_message_id);
    if (!original) {
      const error = parseApiError(new Error('Original turn message is unavailable'));
      if (activeScopeRef.current === activeScope) {
        setSubmitUi({ scope: activeScope, pendingToken: null, error });
      }
      throw error;
    }
    return submitTurn(original.content, turn.node_id ?? undefined);
  };

  const chatDisabledReason = activeProject === null
    ? 'Open a project to chat'
    : !activeProject.can_chat
      ? activeProject.readiness_reason ?? activeProject.scan_status
      : activeSession === null
        ? 'Start a new conversation to chat'
        : !activeSession.available
          ? activeSession.readonly_reason ?? 'project_path_unavailable'
          : activeTurn !== null
            ? 'A turn is already in progress'
            : null;

  return {
    projectsQuery,
    sessionsQuery,
    messagesQuery,
    turnsQuery,
    latestTurnQuery,
    activeProject,
    activeSession,
    projects: projectsQuery.data?.projects ?? [],
    sessions: sessionsQuery.data ?? [],
    messages: messagesQuery.data ?? [],
    turns,
    latestTurn,
    activeTurn,
    chatDisabled: chatDisabledReason !== null,
    chatDisabledReason,
    selectProject,
    selectSession,
    openProject,
    createSession,
    changeRole: (role: ProjectSession['role'], confirmed: boolean) =>
      roleMutation.mutateAsync({ role, confirmed }),
    submitTurn,
    cancelTurn,
    retryTurn,
    submitError: submitUi.scope === activeScope ? submitUi.error : null,
    isSubmitting: submitUi.scope === activeScope && submitUi.pendingToken !== null,
    openMutation,
    createSessionMutation,
    roleMutation,
    submitMutation,
    cancelMutation,
  };
}

/** Load roots and requested branches; project ID input exits as one incrementally merged node list. */
export function useProgressivePlanMap(projectId: string | null) {
  const [nodesById, setNodesById] = useState<Map<string, PlanMapNode>>(() => new Map());
  const [changeSeq, setChangeSeq] = useState(0);
  const overviewQuery = useQuery({
    queryKey: ['project-map-overview', projectId],
    queryFn: () => projectMapApi.overview(projectId!),
    enabled: projectId !== null,
    retry: false,
  });

  useEffect(() => {
    setNodesById(new Map());
    setChangeSeq(0);
  }, [projectId]);
  useEffect(() => {
    if (!overviewQuery.data) return;
    setNodesById((current) => {
      const next = new Map(current);
      for (const node of overviewQuery.data.roots) next.set(node.id, node);
      return next;
    });
    setChangeSeq(overviewQuery.data.change_seq);
  }, [overviewQuery.data]);

  const changesQuery = useQuery({
    queryKey: ['project-map-changes', projectId, changeSeq],
    queryFn: () => projectMapApi.changes(projectId!, changeSeq),
    enabled: projectId !== null && overviewQuery.isSuccess,
    retry: false,
    refetchInterval: 2_000,
  });
  useEffect(() => {
    const changes = changesQuery.data;
    if (!changes || changes.items.length === 0 || !projectId) return;
    const changedNodeIds = [...new Set(
      changes.items
        .filter((item) => item.entity_type === 'plan_node' && item.operation !== 'remove')
        .map((item) => item.entity_id),
    )];
    void Promise.all(changedNodeIds.map((nodeId) => projectMapApi.node(projectId, nodeId))).then((nodes) => {
      setNodesById((current) => {
        const next = new Map(current);
        for (const item of changes.items) {
          if (item.entity_type === 'plan_node' && item.operation === 'remove') next.delete(item.entity_id);
        }
        for (const node of nodes) next.set(node.id, node);
        return next;
      });
      setChangeSeq(changes.last_seq);
    });
  }, [changesQuery.data, projectId]);

  /** Fetch one hierarchy level; parent input exits after merging only its direct children. */
  const expand = async (parentId: string) => {
    if (!projectId) throw new Error('project_not_selected');
    const targetProjectId = projectId;
    const page = await fetchAllPages(
      (cursor) => projectMapApi.children(targetProjectId, parentId, cursor, 100),
      Number.POSITIVE_INFINITY,
    );
    setNodesById((current) => {
      const next = new Map(current);
      for (const node of page.items) next.set(node.id, node);
      return next;
    });
  };

  const nodes = useMemo(() => {
    /** Compute visible hierarchy depth; node input exits with a cycle-safe integer for parent-first order. */
    const depthOf = (node: PlanMapNode) => {
      let depth = 0;
      let parentId = node.parent_id;
      const seen = new Set<string>();
      while (parentId && !seen.has(parentId)) {
        seen.add(parentId);
        const parent = nodesById.get(parentId);
        if (!parent) break;
        depth += 1;
        parentId = parent.parent_id;
      }
      return depth;
    };
    return [...nodesById.values()].sort(
      (left, right) => depthOf(left) - depthOf(right) || left.order - right.order || left.id.localeCompare(right.id),
    );
  }, [nodesById]);
  return { nodes, expand, overviewQuery, changesQuery, changeSeq };
}
