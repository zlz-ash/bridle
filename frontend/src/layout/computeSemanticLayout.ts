import type {
  CodeEntity,
  CodeRelation,
  ModuleCandidate,
  ModuleEdge,
  SemanticAnnotation,
} from '../api/types';
import type { Layout, LaidOutEdge, LaidOutNode } from './computeLayout';
import { MAX_RENDER_NODES } from '../hooks/projectMapPaging';

const W = 260;
const H = 104;
const COL_GAP = 80;
const ROW_GAP = 90;
const X0 = 30;
const Y0 = 62;
const COLS = 4;

function activeAnnotationBySource(annotations: SemanticAnnotation[]): Map<string, SemanticAnnotation> {
  const map = new Map<string, SemanticAnnotation>();
  for (const annotation of annotations) {
    if (annotation.status !== 'active') continue;
    const existing = map.get(annotation.source_id);
    if (!existing || annotation.confidence > existing.confidence) {
      map.set(annotation.source_id, annotation);
    }
  }
  return map;
}

export type SemanticLayoutResult = Layout & {
  renderTruncated: boolean;
  renderedCount: number;
  totalEntityCount: number;
  semanticModuleCount: number;
  viewMode: 'modules' | 'facts';
};

export type SemanticLayoutOptions = {
  moduleCandidates?: Array<Pick<
    ModuleCandidate,
    'id' | 'module_id' | 'name' | 'confidence' | 'member_entity_ids'
  > & Partial<Pick<ModuleCandidate, 'metrics' | 'files'>> & {
    source?: string;
    status: string;
  }>;
  moduleEdges?: Array<Pick<
    ModuleEdge,
    'id' | 'source_candidate_id' | 'target_candidate_id' | 'kind' | 'weight'
  >>;
  showRawFacts?: boolean;
};

/** Lay out code entities, relations, annotations, and debt hints for the semantic map canvas. */
export function computeSemanticLayout(
  entities: CodeEntity[],
  debtNodes: string[],
  relations: CodeRelation[] = [],
  annotations: SemanticAnnotation[] = [],
  blindSpotEntityIds: Set<string> = new Set(),
  renderLimit: number = MAX_RENDER_NODES,
  options: SemanticLayoutOptions = {},
): SemanticLayoutResult {
  const nodes: LaidOutNode[] = [];
  const annotationMap = activeAnnotationBySource(annotations);
  const boundedLimit = Math.max(1, renderLimit);
  const activeCandidates = (options.moduleCandidates ?? []).filter(
    (candidate) => candidate.status !== 'stale' && candidate.status !== 'rejected',
  );
  const aiCandidates = activeCandidates.filter((candidate) => candidate.source === 'ai');
  const semanticCandidates = aiCandidates.length > 0 ? aiCandidates : activeCandidates;
  const useModuleView = !options.showRawFacts && semanticCandidates.length > 0;

  if (useModuleView) {
    const renderCandidates = semanticCandidates.slice(0, boundedLimit);
    for (const [index, candidate] of renderCandidates.entries()) {
      const row = Math.floor(index / COLS);
      const col = row % 2 === 0 ? index % COLS : COLS - 1 - (index % COLS);
      const factCount = candidate.member_entity_ids?.length
        ?? Number(candidate.metrics?.fact_count ?? candidate.files?.length ?? 0);
      nodes.push({
        id: candidate.id,
        plan_node_id: candidate.id,
        title: `${candidate.name} · ${factCount} 个事实 (${Math.round(candidate.confidence * 100)}%)`,
        type: 'module',
        status: candidate.status === 'confirmed' ? 'ready' : 'mapping',
        x: X0 + col * (W + COL_GAP),
        y: Y0 + row * (H + ROW_GAP),
        w: W,
        h: H,
        raw: {
          id: candidate.id,
          title: candidate.name,
          node_type: 'module',
          order: index,
          depends_on: [],
          status: candidate.status === 'confirmed' ? 'ready' : 'mapping',
        },
      });
    }
    const nodeIds = new Set(nodes.map((node) => node.id));
    const edgesByDirection = new Map<string, LaidOutEdge>();
    for (const edge of options.moduleEdges ?? []) {
      if (!nodeIds.has(edge.source_candidate_id) || !nodeIds.has(edge.target_candidate_id)) continue;
      const key = `${edge.source_candidate_id}\u0000${edge.target_candidate_id}`;
      const count = Math.max(1, Math.round(edge.weight));
      const live = edge.kind === 'calls' || edge.kind === 'imports';
      const existing = edgesByDirection.get(key);
      if (existing) {
        existing.count = (existing.count ?? 1) + count;
        existing.live = existing.live || live;
        continue;
      }
      edgesByDirection.set(key, {
        from: edge.source_candidate_id,
        to: edge.target_candidate_id,
        kind: 'flow',
        live,
        count,
      });
    }
    const edges = [...edgesByDirection.values()];
    return {
      nodes,
      edges,
      lane: null,
      renderTruncated: semanticCandidates.length > boundedLimit,
      renderedCount: nodes.length,
      totalEntityCount: entities.length,
      semanticModuleCount: semanticCandidates.length,
      viewMode: 'modules',
    };
  }

  const renderEntities = entities.slice(0, boundedLimit);

  for (const [index, entity] of renderEntities.entries()) {
    const row = Math.floor(index / COLS);
    const col = row % 2 === 0 ? index % COLS : COLS - 1 - (index % COLS);
    const isTest = entity.kind === 'test';
    const annotation = annotationMap.get(entity.id);
    const hasBlindSpot = blindSpotEntityIds.has(entity.id);
    const titleSuffix = annotation
      ? ` (${Math.round(annotation.confidence * 100)}%)`
      : hasBlindSpot
        ? ' ⚠'
        : '';
    nodes.push({
      id: entity.id,
      plan_node_id: entity.id,
      title: (entity.path.includes('::') ? entity.path.split('::').pop() ?? entity.name : entity.name) + titleSuffix,
      type: isTest ? 'test' : hasBlindSpot ? 'debt' : entity.kind,
      status: isTest ? 'test' : annotation ? 'mapping' : entity.kind,
      x: X0 + col * (W + COL_GAP),
      y: Y0 + row * (H + ROW_GAP),
      w: W,
      h: H,
      raw: {
        id: entity.id,
        title: entity.path,
        node_type: entity.kind,
        order: index,
        depends_on: [],
        status: isTest ? 'pending' : annotation ? 'mapping' : 'ready',
      },
    });
  }

  const offset = nodes.length;
  for (const [index, debtId] of debtNodes.entries()) {
    if (nodes.length >= boundedLimit) break;
    const slot = offset + index;
    const row = Math.floor(slot / COLS);
    const col = row % 2 === 0 ? slot % COLS : COLS - 1 - (slot % COLS);
    const label = debtId.replace(/^debt:/, '').replace(':', ' ↔ ');
    nodes.push({
      id: debtId,
      plan_node_id: debtId,
      title: `⚠️ 债务 ${label}`,
      type: 'debt',
      status: 'debt',
      x: X0 + col * (W + COL_GAP),
      y: Y0 + row * (H + ROW_GAP),
      w: W,
      h: H,
      raw: {
        id: debtId,
        title: label,
        node_type: 'debt',
        order: slot,
        depends_on: [],
        status: 'blocked',
      },
    });
  }

  const nodeIds = new Set(nodes.map((node) => node.id));
  const edges: LaidOutEdge[] = relations
    .filter(
      (relation) =>
        relation.kind !== 'contains'
        && nodeIds.has(relation.source_id)
        && nodeIds.has(relation.target_id),
    )
    .map((relation) => ({
      from: relation.source_id,
      to: relation.target_id,
      kind: 'flow' as const,
      live: relation.kind === 'calls' || relation.kind === 'imports',
    }));

  return {
    nodes,
    edges,
    lane: null,
    renderTruncated: entities.length > boundedLimit,
    renderedCount: nodes.length,
    totalEntityCount: entities.length,
    semanticModuleCount: semanticCandidates.length,
    viewMode: 'facts',
  };
}
