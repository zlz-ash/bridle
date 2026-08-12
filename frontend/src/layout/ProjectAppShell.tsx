import { useEffect, useMemo, useRef, useState } from 'react';
import { Flow } from '../components/Flow';
import { Header, type HeaderSession, type HeaderStats } from '../components/surfaces/Header';
import { ConversationCard } from '../components/surfaces/ConversationCard';
import { InputBar } from '../components/surfaces/InputBar';
import { IslandPill, type IslandStatus } from '../components/surfaces/IslandPill';
import { RightInspector, type InspectorTab } from '../components/surfaces/RightInspector';
import { WorkspaceSwitcher, type WorkspaceEntry } from '../components/WorkspaceSwitcher';
import { Badge, Button } from '../components/ds';
import { Toast } from '../components/ds/Toast';
import { computeLayout, type Layout } from './computeLayout';
import { computeElkLayout } from './elkLayout';
import { computeSemanticLayout } from './computeSemanticLayout';
import { toTurnSubmissionFailure } from './turnSubmissionFailure';
import { useProgressivePlanMap, useProjectRuntime } from '../hooks/useProjectRuntime';
import { useProjectMapLayers } from '../hooks/useProjectMapLayers';
import { useProjectScanJob } from '../hooks/useProjectScanJob';
import { useSystemHealth } from '../hooks/useSystemHealth';
import { projectMapApi } from '../api/endpoints';
import type {
  CodeEntity,
  MapScanJob,
  MapScanStatus,
  ModuleCandidate,
  NodeRead,
  PlanMapNode,
  ProjectSession,
  Turn,
  TurnStatus,
} from '../api/types';

const INSPECTOR_W_KEY = 'bridle.inspector.w';

const TURN_STATUS_LABELS: Record<TurnStatus, { label: string; detail: string }> = {
  queued: { label: '已排队', detail: '请求已接受，正在等待处理。' },
  running: { label: '处理中', detail: 'Bridle 正在处理这个请求。' },
  retrying: { label: '正在重试', detail: '服务正在安全地重试本次处理。' },
  waiting_child: { label: '等待子任务', detail: '正在等待子任务返回结果。' },
  completed: { label: '已完成', detail: '本次处理已经完成。' },
  blocked: { label: '已阻塞', detail: '需要调整请求或项目状态后重试。' },
  failed: { label: '处理失败', detail: '本次处理未能完成，可以稍后重试。' },
  interrupted: { label: '已中断', detail: '服务恢复时无法安全续接，请重新发起。' },
  cancelled: { label: '已取消', detail: '本次处理已取消。' },
};

const RETRYABLE_TURN_STATUSES = new Set<TurnStatus>(['blocked', 'failed', 'interrupted', 'cancelled']);
const ACTIVE_TURN_STATUSES = new Set<TurnStatus>(['queued', 'running', 'retrying', 'waiting_child']);

type ScanPresentation = {
  label: string;
  detail: string;
  tone: 'idle' | 'running' | 'completed' | 'failed';
  alert: boolean;
};

function scanPresentation(
  job: MapScanJob | null,
  projectScanStatus: MapScanStatus,
  loading: boolean,
  loadFailed: boolean,
): ScanPresentation {
  if (projectScanStatus === 'stale' && job?.status === 'completed') {
    return {
      label: '项目地图需要重新扫描',
      detail: '项目内容已经变化，请重新开始扫描。',
      tone: 'idle',
      alert: false,
    };
  }
  if (job === null) {
    if (loading) {
      return {
        label: '正在读取扫描状态',
        detail: '正在恢复这个项目上次保存的扫描记录。',
        tone: 'running',
        alert: false,
      };
    }
    if (loadFailed) {
      return {
        label: '无法读取扫描状态',
        detail: '暂时无法确认项目是否已扫描，请稍后重试。',
        tone: 'failed',
        alert: true,
      };
    }
    if (projectScanStatus === 'stale') {
      return {
        label: '项目地图需要重新扫描',
        detail: '项目内容已经变化，请重新开始扫描。',
        tone: 'idle',
        alert: false,
      };
    }
    return {
      label: '尚未扫描',
      detail: '打开项目不会自动扫描，请手动开始扫描。',
      tone: 'idle',
      alert: false,
    };
  }

  if (job.status === 'queued') {
    return {
      label: '扫描已排队',
      detail: '任务已经保存，正在等待开始。',
      tone: 'running',
      alert: false,
    };
  }
  if (job.status === 'running') {
    return {
      label: job.recovery_reason ? '正在恢复扫描' : '正在扫描',
      detail: `正在处理项目文件，已发现 ${job.entity_count} 个实体。`,
      tone: 'running',
      alert: false,
    };
  }
  if (job.status === 'cancelling') {
    return {
      label: '正在取消扫描',
      detail: '取消请求已经保存，正在安全停止任务。',
      tone: 'running',
      alert: false,
    };
  }
  if (job.status === 'failed') {
    if (
      job.phase === 'ai_analysis'
      && (job.scan_status === 'ready' || job.scan_status === 'needs_arbitration')
    ) {
      return {
        label: 'AI analysis failed',
        detail: 'AI analysis failed; the static semantic map is still available.',
        tone: 'failed',
        alert: true,
      };
    }
    return {
      label: '扫描失败',
      detail: '本次扫描未能完成，可以重新扫描。',
      tone: 'failed',
      alert: true,
    };
  }
  if (job.status === 'cancelled') {
    return {
      label: '扫描已取消',
      detail: '本次扫描已停止，可以重新扫描。',
      tone: 'idle',
      alert: false,
    };
  }
  if (job.status === 'interrupted') {
    return {
      label: '扫描因服务重启中断',
      detail: '服务恢复后无法安全续接，请重新扫描。',
      tone: 'failed',
      alert: true,
    };
  }
  if (job.scan_status === 'needs_arbitration') {
    return {
      label: '扫描完成，等待确认',
      detail: '请先处理地图中的待确认项，再开始聊天。',
      tone: 'idle',
      alert: false,
    };
  }
  if (job.scan_status === 'ready' && job.entity_count === 0) {
    return {
      label: '扫描完成，项目为空',
      detail: '没有发现可索引的代码实体，仍可创建对话。',
      tone: 'completed',
      alert: false,
    };
  }
  if (job.scan_status === 'ready') {
    return {
      label: '扫描完成，可以聊天',
      detail: `已索引 ${job.entity_count} 个实体。`,
      tone: 'completed',
      alert: false,
    };
  }
  return {
    label: '扫描已完成',
    detail: '项目地图已经保存。',
    tone: 'completed',
    alert: false,
  };
}

type ScanStatusNoticeProps = {
  job: MapScanJob | null;
  projectScanStatus: MapScanStatus;
  loading: boolean;
  loadFailed: boolean;
  starting: boolean;
  cancelling: boolean;
  retrying: boolean;
  reloading: boolean;
  operationFailed: boolean;
  onReload: () => void;
  onStart: () => void;
  onCancel: () => void;
  onRetry: () => void;
};

/** Show the persisted scan lifecycle separately from conversation turns. */
function ScanStatusNotice({
  job,
  projectScanStatus,
  loading,
  loadFailed,
  starting,
  cancelling,
  retrying,
  reloading,
  operationFailed,
  onReload,
  onStart,
  onCancel,
  onRetry,
}: ScanStatusNoticeProps) {
  const presentation = scanPresentation(job, projectScanStatus, loading, loadFailed);
  const canStart = !loading && !loadFailed && (
    job === null || (projectScanStatus === 'stale' && job.status === 'completed')
  );
  const canReload = loadFailed;
  const canCancel = job?.status === 'queued' || job?.status === 'running' || job?.status === 'cancelling';
  const canRetry = job !== null
    && (job.status === 'failed' || job.status === 'cancelled' || job.status === 'interrupted')
    && job.retryable;
  const accent = presentation.tone === 'failed'
    ? 'var(--accent-copper)'
    : presentation.tone === 'completed'
      ? 'var(--accent-sage)'
      : presentation.tone === 'running'
        ? 'var(--accent-amber)'
        : 'var(--border-subtle)';
  return (
    <div
      className="bridle-scan-status"
      data-testid="scan-status"
      role={presentation.alert ? 'alert' : 'status'}
      aria-live={presentation.alert ? 'assertive' : 'polite'}
      aria-atomic="true"
      style={{
        minWidth: 300, maxWidth: 440, padding: '11px 13px', borderRadius: 10,
        background: 'var(--surface-elevated)', border: `1px solid ${accent}`,
        boxShadow: 'var(--shadow-lg)', display: 'flex', alignItems: 'center', gap: 12,
      }}
    >
      <div style={{ flex: 1, minWidth: 0 }}>
        <strong>{presentation.label}</strong>
        <div style={{ color: 'var(--text-cream-3)', fontSize: 12 }}>{presentation.detail}</div>
        {operationFailed ? (
          <div style={{ color: 'var(--accent-copper)', fontSize: 12 }}>扫描操作未完成，请重试。</div>
        ) : null}
      </div>
      {canReload ? (
        <Button size="sm" variant="primary" disabled={reloading} onClick={onReload}>
          {reloading ? '正在读取' : '重新读取'}
        </Button>
      ) : null}
      {canStart ? (
        <Button size="sm" variant="primary" disabled={starting} onClick={onStart}>
          {starting ? '正在启动' : '开始扫描'}
        </Button>
      ) : null}
      {canCancel ? (
        <Button
          size="sm"
          variant="ghost"
          disabled={cancelling || job?.status === 'cancelling'}
          onClick={onCancel}
        >
          {cancelling || job?.status === 'cancelling' ? '正在取消' : '取消扫描'}
        </Button>
      ) : null}
      {canRetry ? (
        <Button size="sm" variant="primary" disabled={retrying} onClick={onRetry}>
          {retrying ? '正在重新扫描' : '重新扫描'}
        </Button>
      ) : null}
    </div>
  );
}

function sanitizedTurnDetail(turn: Turn): string {
  if (turn.status !== 'failed') return TURN_STATUS_LABELS[turn.status].detail;
  if (turn.error_code === 'snapshot_mismatch' || turn.error_code === 'map_revision_changed') {
    return '项目状态已经变化，请查看最新地图后重新发起。';
  }
  if (turn.error_code === 'invalid_schema') return '服务返回了无效结果，请重新发起。';
  if (turn.error_code === 'upstream_timeout') return '服务响应超时，请稍后重试。';
  if (turn.error_code === 'upstream_provider_error' || turn.error_code === 'provider_unavailable') {
    return '服务暂时不可用，请稍后重试。';
  }
  return TURN_STATUS_LABELS.failed.detail;
}

type TurnStatusNoticeProps = {
  turn: Turn;
  cancelling: boolean;
  retrying: boolean;
  onCancel: () => void;
  onRetry: () => void;
};

/** Render only stable status/error facts; raw backend summaries never enter visible UI. */
function TurnStatusNotice({ turn, cancelling, retrying, onCancel, onRetry }: TurnStatusNoticeProps) {
  const presentation = TURN_STATUS_LABELS[turn.status];
  const canCancel = ACTIVE_TURN_STATUSES.has(turn.status);
  const canRetry = RETRYABLE_TURN_STATUSES.has(turn.status);
  return (
    <div
      role={turn.status === 'failed' || turn.status === 'interrupted' ? 'alert' : 'status'}
      aria-live={turn.status === 'failed' || turn.status === 'interrupted' ? 'assertive' : 'polite'}
      aria-atomic="true"
      data-turn-status={turn.status}
      style={{
        position: 'absolute', left: '50%', bottom: 92, transform: 'translateX(-50%)',
        zIndex: 24, minWidth: 300, maxWidth: 560, padding: '10px 14px', borderRadius: 10,
        background: 'var(--surface-elevated)', border: '1px solid var(--border-subtle)',
        boxShadow: 'var(--shadow-lg)', display: 'flex', alignItems: 'center', gap: 12,
      }}
    >
      <div style={{ flex: 1 }}>
        <strong>{presentation.label}</strong>
        <div style={{ color: 'var(--text-cream-3)', fontSize: 12 }}>{sanitizedTurnDetail(turn)}</div>
      </div>
      {canCancel ? (
        <Button size="sm" variant="ghost" disabled={cancelling} onClick={onCancel}>
          {cancelling ? '正在取消' : '取消'}
        </Button>
      ) : null}
      {canRetry ? (
        <Button size="sm" variant="primary" disabled={retrying} onClick={onRetry}>
          {retrying ? '正在重试' : '重试'}
        </Button>
      ) : null}
    </div>
  );
}

/** Read the saved drawer width; no input exits as a bounded pixel width. */
function loadInspectorWidth(): number {
  const raw = Number(localStorage.getItem(INSPECTOR_W_KEY));
  return Number.isFinite(raw) && raw >= 280 && raw <= 720 ? raw : 400;
}

/** Adapt a map node for the existing inspector; map input exits without a full-plan fetch. */
function toInspectorNode(node: PlanMapNode, projectId: string): NodeRead {
  const now = new Date(0).toISOString();
  const files = Array.isArray(node.files) ? node.files.map(String) : [];
  const tests = Array.isArray(node.tests) ? node.tests.map(String) : [];
  return {
    id: node.id,
    plan_id: projectId,
    plan_node_id: node.id,
    title: node.title,
    goal: node.goal,
    node_type: node.node_type,
    order: node.order,
    depends_on: node.depends_on,
    files,
    tests,
    test_details: tests.map((command) => ({ command, purpose: '' })),
    test_count: tests.length,
    metrics: {}, constraints: {}, review_checks: [], expected_outputs: {}, interfaces: {},
    read_set: [], write_set: [], readonly_context: [], conflict_contributions: [],
    status: node.status,
    created_at: now,
    updated_at: now,
  };
}

/** Adapt one visible semantic map item for the shared inspector without a plan-node request. */
function toSemanticInspectorNode(
  selectedId: string | null,
  projectId: string,
  entities: CodeEntity[],
  moduleCandidates: ModuleCandidate[],
): NodeRead | null {
  if (!selectedId) return null;
  const now = new Date(0).toISOString();
  const module = moduleCandidates.find((candidate) => candidate.id === selectedId);
  const entity = entities.find((candidate) => candidate.id === selectedId);
  if (!module && !entity && !selectedId.startsWith('debt:')) return null;
  const files = module
    ? (module.files ?? []).map((file) => file.file_path)
    : entity
      ? [entity.path.split('::', 1)[0]]
      : [];
  const title = module?.name ?? entity?.name ?? selectedId.replace(/^debt:/, '');
  const goal = module
    ? `语义模块，包含 ${module.member_entity_ids?.length ?? files.length} 个实体，置信度 ${Math.round(module.confidence * 100)}%。`
    : entity?.path ?? '静态分析发现的地图关联项。';
  return {
    id: selectedId,
    plan_id: projectId,
    plan_node_id: selectedId,
    title,
    goal,
    node_type: module ? 'module' : entity?.kind ?? 'debt',
    order: 0,
    depends_on: [],
    files,
    tests: [],
    test_details: [],
    test_count: 0,
    metrics: module?.metrics ?? entity?.payload ?? {},
    constraints: {},
    review_checks: [],
    expected_outputs: {},
    interfaces: {},
    read_set: files,
    write_set: [],
    readonly_context: files,
    conflict_contributions: [],
    status: module
      ? module.status === 'confirmed' ? 'ready' : 'pending'
      : selectedId.startsWith('debt:') ? 'blocked' : 'ready',
    created_at: module?.created_at ?? now,
    updated_at: module?.confirmed_at ?? module?.created_at ?? now,
  };
}

/** Render the project shell; runtime hook inputs exit as project-scoped map and chat UI. */
export function ProjectAppShell() {
  const runtime = useProjectRuntime();
  const systemHealth = useSystemHealth();
  const scan = useProjectScanJob(runtime.activeProject?.id ?? null);
  const planMap = useProgressivePlanMap(runtime.activeProject?.id ?? null);
  const mapLayers = useProjectMapLayers(runtime.activeProject?.id ?? null);
  const [mapView, setMapView] = useState<'plan' | 'semantic'>('semantic');
  const [showRawFacts, setShowRawFacts] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [nodeDetail, setNodeDetail] = useState<PlanMapNode | null>(null);
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [tab, setTab] = useState<InspectorTab>('Node Info');
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [inspectorW, setInspectorW] = useState(loadInspectorWidth);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [draft, setDraft] = useState('');
  const [candidateDecisionKey, setCandidateDecisionKey] = useState<string | null>(null);
  const [candidateDecisionError, setCandidateDecisionError] = useState<string | null>(null);
  const [candidateDecisionNotice, setCandidateDecisionNotice] = useState<string | null>(null);
  const [optimisticResolvedArbitrationIds, setOptimisticResolvedArbitrationIds] = useState<Set<string>>(
    () => new Set(),
  );
  const draftRef = useRef(draft);
  const activeSessionIdRef = useRef(runtime.activeSession?.id ?? null);
  const submissionRef = useRef(0);
  draftRef.current = draft;
  activeSessionIdRef.current = runtime.activeSession?.id ?? null;

  useEffect(() => {
    setOptimisticResolvedArbitrationIds(new Set());
    setCandidateDecisionNotice(null);
    setCandidateDecisionError(null);
  }, [runtime.activeProject?.id]);

  useEffect(() => {
    localStorage.setItem(INSPECTOR_W_KEY, String(Math.round(inspectorW)));
  }, [inspectorW]);
  useEffect(() => {
    setSelected(null);
    setInspectorOpen(false);
    setHistoryOpen(false);
    setMapView('semantic');
    setShowRawFacts(false);
    setNodeDetail(null);
    setCandidateDecisionKey(null);
    setCandidateDecisionError(null);
  }, [runtime.activeProject?.id, runtime.activeSession?.id]);

  useEffect(() => {
    if (!selected || !runtime.activeProject || mapView !== 'plan') {
      setNodeDetail(null);
      return;
    }
    void projectMapApi.node(runtime.activeProject.id, selected).then(setNodeDetail).catch(() => setNodeDetail(null));
  }, [selected, runtime.activeProject?.id, mapView]);
  useEffect(() => {
    /** Bind conversation history; keyboard input exits by toggling the session overlay. */
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey && (event.key === 'k' || event.key === 'K')) {
        if (!runtime.activeProject) return;
        event.preventDefault();
        setHistoryOpen((open) => !open);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [runtime.activeProject?.id]);

  const workspaces: WorkspaceEntry[] = runtime.projects.map((project) => ({
    id: project.id,
    name: project.name,
    path: project.path,
  }));
  const blindSpotEntityIds = useMemo(() => {
    const ids = new Set<string>();
    for (const spot of mapLayers.blindSpots) {
      if (!spot.file_path) continue;
      for (const entity of mapLayers.entities) {
        if (entity.path === spot.file_path || entity.path.startsWith(`${spot.file_path}::`)) {
          ids.add(entity.id);
        }
      }
    }
    return ids;
  }, [mapLayers.blindSpots, mapLayers.entities]);
  const planLayout = useMemo(() => computeLayout(planMap.nodes), [planMap.nodes]);
  const semanticLayout = useMemo(
    () => computeSemanticLayout(
      mapLayers.entities,
      mapLayers.debtNodes,
      mapLayers.relations,
      mapLayers.activeAnnotations,
      blindSpotEntityIds,
      mapLayers.renderLimit,
      {
        moduleCandidates: mapLayers.moduleCandidates,
        moduleEdges: mapLayers.moduleEdges,
        showRawFacts,
      },
    ),
    [
      mapLayers.entities,
      mapLayers.debtNodes,
      mapLayers.relations,
      mapLayers.activeAnnotations,
      blindSpotEntityIds,
      mapLayers.renderLimit,
      mapLayers.moduleCandidates,
      mapLayers.moduleEdges,
      showRawFacts,
    ],
  );
  const semanticGraphLayout = useMemo<Layout>(() => ({
    nodes: semanticLayout.nodes,
    edges: semanticLayout.edges,
    lane: semanticLayout.lane,
  }), [semanticLayout.edges, semanticLayout.lane, semanticLayout.nodes]);
  const baseLayout = mapView === 'plan'
    ? planLayout
    : semanticGraphLayout;
  const baseLayoutSnapshot = JSON.stringify(baseLayout);
  const [layout, setLayout] = useState<Layout>(baseLayout);
  useEffect(() => {
    let current = true;
    setLayout(baseLayout);
    void computeElkLayout(baseLayout)
      .then((next) => {
        if (current) setLayout(next);
      })
      .catch((error: unknown) => {
        console.info('[map-layout]', {
          action: 'elk.fallback',
          status: 'completed',
          nodeCount: baseLayout.nodes.length,
          edgeCount: baseLayout.edges.length,
          errorCode: error instanceof Error ? error.name : 'unknown_error',
        });
      });
    return () => {
      current = false;
    };
  }, [baseLayoutSnapshot]);
  const counts = useMemo(() => ({
    total: layout.nodes.length,
    completed: planLayout.nodes.filter((node) => node.status === 'completed').length,
    running: planLayout.nodes.filter((node) => node.status === 'running').length,
    blocked: planLayout.nodes.filter((node) => node.status === 'blocked' || node.status === 'drifted').length,
  }), [layout.nodes.length, planLayout.nodes]);
  const selectedMapNode = planMap.nodes.find((node) => node.id === selected) ?? nodeDetail;
  const selectedInspectorNode = runtime.activeProject
    ? mapView === 'plan' && selectedMapNode
      ? toInspectorNode(selectedMapNode, runtime.activeProject.id)
      : toSemanticInspectorNode(
          selected,
          runtime.activeProject.id,
          mapLayers.entities,
          mapLayers.moduleCandidates,
        )
    : null;

  const headerStats: HeaderStats = {
    total: counts.total,
    done: counts.completed,
    running: counts.running,
    blocked: counts.blocked,
  };
  const headerSession: HeaderSession = {
    workspace: runtime.activeProject?.name ?? 'No project',
    id: runtime.activeSession?.id.slice(0, 8) ?? null,
    status: counts.running > 0 ? 'running' : counts.blocked > 0 ? 'failed' : counts.completed > 0 ? 'completed' : 'idle',
  };

  /** Select a map node; node ID input exits with the existing inspector opened. */
  const selectNode = (id: string | null) => {
    setSelected(id);
    if (id) {
      setInspectorOpen(true);
      setTab('Node Info');
    }
  };
  /** Submit one persisted turn; text input exits only after the matching 202 acceptance. */
  const handleSend = async (text: string) => {
    const submission = ++submissionRef.current;
    const sessionId = runtime.activeSession?.id ?? null;
    const submittedDraft = draftRef.current;
    const nodeId = runtime.activeSession?.role === 'executing' ? selected ?? undefined : undefined;
    try {
      await runtime.submitTurn(text, nodeId);
      if (
        submissionRef.current === submission
        && activeSessionIdRef.current === sessionId
        && draftRef.current === submittedDraft
      ) {
        draftRef.current = '';
        setDraft('');
      }
    } catch {
      // submitError is the single sanitized UI source; a rejected POST keeps the draft here.
    }
  };
  /** Change roles only from a user action; target input exits after explicit confirmation. */
  const requestRoleChange = (target: ProjectSession['role']) => {
    const prompt = target === 'executing'
      ? 'Enter execution mode? The agent may modify project source files.'
      : target === 'mapping'
        ? 'Enter mapping mode? Source editing will remain disabled.'
      : target === 'sidecar'
        ? 'Enter sidecar mode? Source editing will remain disabled.'
        : 'Return to planning mode? Source editing will be disabled.';
    if (window.confirm(prompt)) void runtime.changeRole(target, true);
  };

  const decideModuleCandidate = async (candidateId: string, status: 'confirmed' | 'rejected') => {
    if (!runtime.activeProject) return;
    setCandidateDecisionKey(`module:${candidateId}`);
    setCandidateDecisionError(null);
    setCandidateDecisionNotice(null);
    try {
      await projectMapApi.setModuleCandidateStatus(runtime.activeProject.id, candidateId, status);
      await mapLayers.moduleCandidatesQuery.refetch();
    } catch {
      setCandidateDecisionError('Could not update the module candidate. Try again.');
    } finally {
      setCandidateDecisionKey(null);
    }
  };

  const decideInterfaceCandidate = async (candidateId: string, status: 'confirmed' | 'rejected') => {
    if (!runtime.activeProject) return;
    setCandidateDecisionKey(`interface:${candidateId}`);
    setCandidateDecisionError(null);
    setCandidateDecisionNotice(null);
    try {
      await projectMapApi.setModuleInterfaceCandidateStatus(runtime.activeProject.id, candidateId, status);
      await mapLayers.moduleInterfaceCandidatesQuery.refetch();
    } catch {
      setCandidateDecisionError('Could not update the interface candidate. Try again.');
    } finally {
      setCandidateDecisionKey(null);
    }
  };

  const decideArbitration = async (objectionId: string, decision: 'accepted' | 'rejected') => {
    if (!runtime.activeProject) return;
    const projectId = runtime.activeProject.id;
    const startedAt = performance.now();
    setCandidateDecisionKey(`arbitration:${objectionId}`);
    setCandidateDecisionError(null);
    setCandidateDecisionNotice(null);
    setOptimisticResolvedArbitrationIds((current) => {
      const next = new Set(current);
      next.add(objectionId);
      return next;
    });
    console.info('[map-decision]', {
      action: 'arbitration.resolve', status: 'optimistic_applied', projectId, objectionId, decision,
    });
    try {
      await projectMapApi.resolveArbitration(projectId, objectionId, decision);
      setCandidateDecisionNotice(decision === 'accepted' ? '已接受地图注释。' : '已拒绝地图注释。');
      console.info('[map-decision]', {
        action: 'arbitration.resolve', status: 'completed', projectId, objectionId, decision,
        durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
      });
      const refreshStartedAt = performance.now();
      void Promise.allSettled([
        mapLayers.arbitrationQuery.refetch(),
        mapLayers.annotationsQuery.refetch(),
        mapLayers.overviewQuery.refetch(),
        runtime.projectsQuery.refetch(),
      ]).then((results) => {
        console.info('[map-decision]', {
          action: 'arbitration.refresh',
          status: results.some((result) => result.status === 'rejected') ? 'degraded' : 'completed',
          projectId,
          objectionId,
          durationMs: Math.max(0, Math.round(performance.now() - refreshStartedAt)),
        });
      });
    } catch (error) {
      setOptimisticResolvedArbitrationIds((current) => {
        const next = new Set(current);
        next.delete(objectionId);
        return next;
      });
      setCandidateDecisionError('无法更新地图注释，请重试。');
      console.warn('[map-decision]', {
        action: 'arbitration.resolve', status: 'rolled_back', projectId, objectionId, decision,
        reason: error instanceof Error ? error.name : 'unknown_error',
        durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
      });
    } finally {
      setCandidateDecisionKey(null);
    }
  };

  const reviewableModuleCandidates = mapLayers.moduleCandidates.filter(
    (candidate) => candidate.source === 'ai',
  );
  const pendingCandidateCount = reviewableModuleCandidates.filter(
    (candidate) => candidate.status === 'candidate',
  ).length + mapLayers.moduleInterfaceCandidates.filter(
    (candidate) => candidate.status === 'candidate',
  ).length;
  const visiblePendingArbitration = useMemo(
    () => mapLayers.pendingArbitration.filter(
      (item) => !optimisticResolvedArbitrationIds.has(item.id),
    ),
    [mapLayers.pendingArbitration, optimisticResolvedArbitrationIds],
  );
  const pendingMapConfirmationCount = pendingCandidateCount + visiblePendingArbitration.length;
  const needsMapConfirmation = pendingMapConfirmationCount > 0
    || runtime.activeProject?.scan_status === 'needs_arbitration';

  const mapViewControls = (
    <>
      <div className="bridle-map-layer-switch" role="group" aria-label="地图层级">
        <Button
          size="sm"
          variant={mapView === 'plan' ? 'primary' : 'ghost'}
          onClick={() => setMapView('plan')}
        >
          计划地图
        </Button>
        <Button
          size="sm"
          variant={mapView === 'semantic' && !showRawFacts ? 'primary' : 'ghost'}
          onClick={() => { setMapView('semantic'); setShowRawFacts(false); }}
        >
          语义模块
        </Button>
        <Button
          size="sm"
          variant={mapView === 'semantic' && showRawFacts ? 'primary' : 'ghost'}
          onClick={() => { setMapView('semantic'); setShowRawFacts(true); }}
        >
          查看原始事实
        </Button>
      </div>
      {needsMapConfirmation ? (
        <Button
          className="bridle-map-pending"
          size="sm"
          variant="ghost"
          aria-label={pendingMapConfirmationCount > 0
            ? `地图待确认 ${pendingMapConfirmationCount}`
            : '地图待确认'}
          onClick={() => {
            setInspectorOpen(true);
            setTab('Issues');
          }}
        >
          地图待确认{pendingMapConfirmationCount > 0 ? ` ${pendingMapConfirmationCount}` : ''}
        </Button>
      ) : null}
    </>
  );

  const actionBar = runtime.activeProject ? (
    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
      {needsMapConfirmation ? (
        <div className="bridle-chat-map-gate" role="status">
          <span>请先确认地图中的待确认项，再开始聊天。</span>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => {
              setInspectorOpen(true);
              setTab('Issues');
            }}
          >
            查看待确认
          </Button>
        </div>
      ) : null}
      <Button
        size="sm"
        variant="ghost"
        disabled={!scan.isReady || !runtime.activeProject.can_chat || runtime.createSessionMutation.isPending}
        onClick={() => void runtime.createSession()}
      >
        New conversation
      </Button>
      {runtime.sessions.map((session) => (
        <Button
          key={session.id}
          size="sm"
          variant={session.id === runtime.activeSession?.id ? 'primary' : 'ghost'}
          onClick={() => runtime.selectSession(session.id)}
        >
          {session.title}
        </Button>
      ))}
      {runtime.activeSession ? (
        <Button
          size="sm"
          variant="primary"
          disabled={runtime.roleMutation.isPending || !runtime.activeSession.available}
          onClick={() => requestRoleChange(runtime.activeSession!.role === 'planning' ? 'executing' : 'planning')}
        >
          {runtime.activeSession.role === 'planning' ? 'Enter execution' : 'Return to planning'}
        </Button>
      ) : null}
      {runtime.activeSession && runtime.activeSession.role !== 'mapping' ? (
        <Button
          size="sm"
          variant="ghost"
          disabled={runtime.roleMutation.isPending || !runtime.activeSession.available}
          onClick={() => requestRoleChange('mapping')}
        >
          Enter mapping
        </Button>
      ) : null}
      {runtime.activeSession && runtime.activeSession.role !== 'sidecar' ? (
        <Button
          size="sm"
          variant="ghost"
          disabled={runtime.roleMutation.isPending || !runtime.activeSession.available}
          onClick={() => requestRoleChange('sidecar')}
        >
          Enter sidecar
        </Button>
      ) : null}
      {runtime.activeSession?.readonly_reason ? (
        <span style={{ color: 'var(--accent-copper)', fontSize: 12 }}>{runtime.activeSession.readonly_reason}</span>
      ) : null}
    </div>
  ) : null;
  const submitFailure = runtime.submitError
    ? toTurnSubmissionFailure(runtime.submitError)
    : null;
  const retryText = submitFailure?.retryable === undefined
    ? '重试信息不可用'
    : submitFailure.retryable
      ? '可重试'
      : '不可重试';
  const attemptsText = submitFailure?.attempts === undefined
    ? null
    : `已尝试 ${submitFailure.attempts} 次`;
  const observability = systemHealth.data?.observability;
  const observabilityPresentation = systemHealth.isError
    ? { label: '本地追踪已降级', tone: 'failed' as const }
    : observability?.mode === 'off'
      ? { label: '可观测性已关闭', tone: 'idle' as const }
      : observability?.status === 'ready'
        ? { label: '本地追踪正常', tone: 'completed' as const }
        : observability
          ? {
              label: observability.pending_count > 0
                ? `本地追踪已降级（待发送 ${observability.pending_count}）`
                : '本地追踪已降级',
              tone: 'failed' as const,
            }
          : null;

  const noProject = runtime.activeProject === null;
  const noSession = runtime.activeProject !== null && runtime.activeSession === null;
  const conversationVisible = runtime.activeProject !== null && historyOpen;
  const scanChatReady = runtime.activeProject?.can_chat === true;
  const currentScanPresentation = runtime.activeProject
    ? scanPresentation(
        scan.job,
        runtime.activeProject.scan_status,
        scan.latestQuery.isLoading,
        scan.latestQuery.isError,
      )
    : null;
  const showScanStatus = scan.job?.status !== 'completed'
    || runtime.activeProject?.scan_status === 'stale';
  const conversationIslandStatus: IslandStatus = runtime.activeTurn
    ? { tone: 'running', text: TURN_STATUS_LABELS[runtime.activeTurn.status].label }
    : submitFailure
      ? { tone: 'failed', text: '对话发送失败，点击展开查看' }
      : runtime.messages.length > 0
        ? { tone: 'completed', text: `对话 · ${runtime.messages.length} 条消息` }
        : { tone: 'idle', text: '展开对话' };
  const currentLayerInfo = mapView === 'plan'
    ? `计划地图 · 当前层 ${layout.nodes.length} 个节点`
    : showRawFacts
      ? `原始事实 · 当前层 ${semanticLayout.renderedCount} 个实体`
      : `语义模块 · 当前层 ${semanticLayout.nodes.length} 个模块`;
  const scanMapAvailable = scan.job?.status === 'completed' || (
    scan.job?.status === 'failed'
    && ['structure_ready', 'semantic_scanning', 'ready', 'needs_arbitration'].includes(scan.job.scan_status)
  );
  const inputReason = noProject
    ? 'Open a project to chat'
    : !scanChatReady
      ? needsMapConfirmation
        ? undefined
        : currentScanPresentation?.detail ?? '请先完成项目扫描'
      : noSession
      ? 'Start a new conversation to chat'
      : runtime.activeTurn
        ? TURN_STATUS_LABELS[runtime.activeTurn.status].detail
        : runtime.chatDisabledReason
        ?? runtime.activeSession?.readonly_reason
        ?? (runtime.activeSession?.role === 'executing' && !selected
          ? 'Select a plan node before executing'
          : undefined);

  return (
    <div className="bridle-shell">
      <Header
        session={headerSession}
        stats={headerStats}
        inspectorOpen={inspectorOpen}
        onToggleInspector={() => setInspectorOpen((open) => !open)}
        projectControlsDisabled={noProject}
        projectControlsDisabledReason={noProject ? 'Open a project to use this control' : undefined}
        workspaceSlot={(
          <div className="bridle-workspace-slot">
            <WorkspaceSwitcher
              workspaces={workspaces}
              activeId={runtime.activeProject?.id ?? null}
              onSwitch={runtime.selectProject}
              onCreate={({ path }) => { void runtime.openProject(path); }}
            />
            {observabilityPresentation ? (
              <Badge
                role="status"
                aria-live="polite"
                aria-atomic="true"
                tone={observabilityPresentation.tone}
                dot
              >
                {observabilityPresentation.label}
              </Badge>
            ) : null}
          </div>
        )}
        onZoomIn={() => setZoom((value) => Math.min(2, value + 0.1))}
        onZoomOut={() => setZoom((value) => Math.max(0.5, value - 0.1))}
        onZoomFit={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}
      />

      <div className="bridle-body">
        <div className={`bridle-canvas-zone${showScanStatus ? ' bridle-canvas-zone--scan-notice' : ''}`}>
          <div className="bridle-dot-grid" />
          {runtime.activeProject && showScanStatus ? (
            <ScanStatusNotice
              job={scan.job}
              projectScanStatus={runtime.activeProject.scan_status}
              loading={scan.latestQuery.isLoading}
              loadFailed={scan.latestQuery.isError}
              starting={scan.startMutation.isPending}
              cancelling={scan.cancelMutation.isPending}
              retrying={scan.retryMutation.isPending}
              reloading={scan.latestQuery.isFetching}
              operationFailed={
                scan.startMutation.isError || scan.cancelMutation.isError || scan.retryMutation.isError
              }
              onReload={() => { void scan.reload().catch(() => undefined); }}
              onStart={() => { void scan.start().catch(() => undefined); }}
              onCancel={() => { void scan.cancel().catch(() => undefined); }}
              onRetry={() => { void scan.retry().catch(() => undefined); }}
            />
          ) : null}
          {runtime.activeProject ? (
            <div className="bridle-map-toolbar">
              {mapViewControls}
            </div>
          ) : null}
          {runtime.activeProject && !conversationVisible ? (
            <IslandPill status={conversationIslandStatus} onExpand={() => setHistoryOpen(true)} />
          ) : null}
          {noProject ? (
            <div className="bridle-canvas-empty">Open a project to begin</div>
          ) : !scanMapAvailable ? (
            <div className="bridle-canvas-empty">扫描完成后将在这里显示项目地图</div>
          ) : planMap.overviewQuery.isLoading && mapView === 'plan' ? (
            <div className="bridle-canvas-empty">Loading project map…</div>
          ) : mapLayers.entitiesQuery.isLoading && mapView === 'semantic' ? (
            <div className="bridle-canvas-empty">Loading semantic map…</div>
          ) : layout.nodes.length > 0 ? (
            <Flow
              layout={layout}
              selected={selected}
              onSelect={selectNode}
              onExpand={mapView === 'plan' ? (id) => { void planMap.expand(id); } : undefined}
              zoom={zoom}
              setZoom={setZoom}
              pan={pan}
              setPan={setPan}
              drawerOpen={inspectorOpen}
              toggleDrawer={() => setInspectorOpen((open) => !open)}
              showGrid={false}
              counts={counts}
              sessionId={runtime.activeSession?.id ?? null}
              sessionStatus={runtime.activeSession?.status ?? null}
              mapView={mapView}
              layerCounts={{
                codeEntities: mapLayers.entities.length,
                blindSpots: mapLayers.blindSpots.length,
                debt: mapLayers.debtNodes.length,
              }}
            />
          ) : (
            <div className="bridle-canvas-empty">
              {mapView === 'plan' ? 'This project map is empty' : 'No code entities indexed yet'}
            </div>
          )}

          {runtime.activeProject && scanMapAvailable ? (
            <div className="bridle-map-layer-info" role="status">
              <span>{currentLayerInfo}</span>
              {mapView === 'semantic' && showRawFacts && semanticLayout.renderTruncated ? (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => mapLayers.setRenderLimit((limit) => limit + 200)}
                >
                  显示更多
                </Button>
              ) : null}
            </div>
          ) : null}

          {conversationVisible ? (
            <ConversationCard
              messages={runtime.messages.map((message) => ({
                id: message.id,
                role: message.role,
                content: message.content,
                createdAt: message.created_at,
              }))}
              streaming={runtime.isSubmitting || runtime.activeTurn !== null}
              actionBar={actionBar}
              onCollapse={noProject ? undefined : () => setHistoryOpen(false)}
            />
          ) : null}

          {runtime.latestTurn ? (
            <TurnStatusNotice
              turn={runtime.latestTurn}
              cancelling={runtime.cancelMutation.isPending}
              retrying={runtime.isSubmitting}
              onCancel={() => { void runtime.cancelTurn(runtime.latestTurn!.turn_id).catch(() => undefined); }}
              onRetry={() => { void runtime.retryTurn(runtime.latestTurn!).catch(() => undefined); }}
            />
          ) : null}

          {submitFailure ? (
            <div
              style={{
                position: 'absolute',
                left: '50%',
                bottom: runtime.latestTurn ? 178 : 92,
                transform: 'translateX(-50%)',
                zIndex: 25,
              }}
            >
              <Toast
                tone="failed"
                role="alert"
                aria-live="assertive"
                aria-atomic="true"
                title="请求提交失败"
              >
                <div>{submitFailure.summary}</div>
                <div>{attemptsText ? `${retryText} · ${attemptsText}` : retryText}</div>
              </Toast>
            </div>
          ) : null}

          <InputBar
            draft={draft}
            onDraft={(next) => {
              draftRef.current = next;
              setDraft(next);
            }}
            onSend={handleSend}
            onToggleHistory={() => {
              if (!noProject) setHistoryOpen((open) => !open);
            }}
            historyExpanded={conversationVisible}
            historyDisabled={noProject}
            historyDisabledReason={noProject ? 'Open a project to view conversation history' : undefined}
            disabled={!scanChatReady || runtime.chatDisabled || runtime.isSubmitting || runtime.activeTurn !== null || Boolean(inputReason)}
            disabledReason={inputReason}
            placeholder={runtime.activeSession?.role === 'executing'
              ? 'Ask Bridle to execute the next plan node.'
              : 'Refine the project plan.'}
            autoFocus={scanChatReady && !runtime.chatDisabled}
          />
        </div>

        <RightInspector
          open={inspectorOpen}
          tab={tab}
          setTab={setTab}
          width={inspectorW}
          setWidth={setInspectorW}
          node={selectedInspectorNode}
          workspaceLabel={runtime.activeProject?.name ?? null}
          sessionId={runtime.activeSession?.id.slice(0, 8) ?? null}
          blindSpots={mapLayers.blindSpots}
          pendingArbitration={visiblePendingArbitration}
          moduleCandidates={reviewableModuleCandidates}
          moduleInterfaceCandidates={mapLayers.moduleInterfaceCandidates}
          candidateDecisionKey={candidateDecisionKey}
          candidateDecisionError={candidateDecisionError}
          candidateDecisionNotice={candidateDecisionNotice}
          onModuleCandidateDecision={(candidateId, status) => { void decideModuleCandidate(candidateId, status); }}
          onInterfaceCandidateDecision={(candidateId, status) => { void decideInterfaceCandidate(candidateId, status); }}
          onArbitrationDecision={(objectionId, decision) => { void decideArbitration(objectionId, decision); }}
        />
      </div>
    </div>
  );
}
