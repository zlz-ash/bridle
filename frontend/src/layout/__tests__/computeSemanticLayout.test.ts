import { describe, expect, it } from 'vitest';
import { computeSemanticLayout } from '../computeSemanticLayout';
import { MAX_RENDER_NODES } from '../../hooks/projectMapPaging';
import type { CodeEntity, CodeRelation, SemanticAnnotation } from '../../api/types';

describe('computeSemanticLayout', () => {
  it('renders only active annotations and reports render truncation', () => {
    const entities: CodeEntity[] = Array.from({ length: 401 }, (_, index) => ({
      id: `e-${index}`,
      path: `mod/file_${index}.py`,
      kind: 'file',
      name: `file_${index}.py`,
      parent_id: null,
      payload: {},
    }));
    const annotations: SemanticAnnotation[] = [
      {
        id: 'ann-active',
        source_id: 'e-0',
        summary: 'entrypoint',
        evidence: {},
        model: 'test',
        confidence: 0.92,
        file_hash: 'abc',
        status: 'active',
      },
      {
        id: 'ann-pending',
        source_id: 'e-1',
        summary: 'pending guess',
        evidence: {},
        model: 'test',
        confidence: 0.5,
        file_hash: 'abc',
        status: 'pending',
      },
    ];
    const layout = computeSemanticLayout(entities, [], [], annotations, new Set(), MAX_RENDER_NODES);
    expect(layout.renderTruncated).toBe(true);
    expect(layout.renderedCount).toBe(MAX_RENDER_NODES);
    expect(layout.totalEntityCount).toBe(401);
    expect(layout.nodes.find((node) => node.id === 'e-0')?.title).toContain('92%');
    expect(layout.nodes.find((node) => node.id === 'e-1')?.title).not.toContain('%');
  });

  it('draws relation edges between rendered nodes', () => {
    const entities: CodeEntity[] = [
      {
        id: 'e-a',
        path: 'a.py',
        kind: 'file',
        name: 'a.py',
        parent_id: null,
        payload: {},
      },
      {
        id: 'e-b',
        path: 'b.py',
        kind: 'file',
        name: 'b.py',
        parent_id: null,
        payload: {},
      },
    ];
    const relations: CodeRelation[] = [
      { source_id: 'e-a', target_id: 'e-b', kind: 'imports', payload: {} },
    ];
    const layout = computeSemanticLayout(entities, [], relations, [], new Set(), 400);
    expect(layout.edges).toHaveLength(1);
  });

  it('shows merged semantic modules by default and raw indexed facts only when expanded', () => {
    const entities: CodeEntity[] = Array.from({ length: 244 }, (_, index) => ({
      id: `e-${index}`,
      path: `src/file_${index}.py::symbol_${index}`,
      kind: 'function',
      name: `symbol_${index}`,
      parent_id: null,
      payload: {},
    }));
    const moduleCandidates = [
      {
        id: 'static-src',
        module_id: 'src',
        name: 'Static src',
        source: 'static',
        status: 'candidate',
        member_entity_ids: [],
        confidence: 1,
      },
      {
        id: 'ai-core',
        module_id: 'core',
        name: 'Core',
        source: 'ai',
        status: 'candidate',
        member_entity_ids: entities.slice(0, 120).map((entity) => entity.id),
        confidence: 0.94,
      },
      {
        id: 'ai-api',
        module_id: 'api',
        name: 'API',
        source: 'ai',
        status: 'candidate',
        member_entity_ids: entities.slice(120).map((entity) => entity.id),
        confidence: 0.91,
      },
    ];
    const moduleEdges = [
      {
        id: 'edge-core-api',
        source_candidate_id: 'ai-core',
        target_candidate_id: 'ai-api',
        kind: 'calls',
        weight: 3,
      },
      {
        id: 'edge-core-api-imports',
        source_candidate_id: 'ai-core',
        target_candidate_id: 'ai-api',
        kind: 'imports',
        weight: 2,
      },
      {
        id: 'edge-api-core',
        source_candidate_id: 'ai-api',
        target_candidate_id: 'ai-core',
        kind: 'depends_on',
        weight: 1,
      },
    ];

    const semantic = computeSemanticLayout(
      entities,
      [],
      [],
      [],
      new Set(),
      400,
      { moduleCandidates, moduleEdges, showRawFacts: false },
    );
    expect(semantic.viewMode).toBe('modules');
    expect(semantic.nodes.map((node) => node.id)).toEqual(['ai-core', 'ai-api']);
    expect(semantic.nodes[0]?.title).toContain('120');
    expect(semantic.edges).toEqual([
      expect.objectContaining({ from: 'ai-core', to: 'ai-api', count: 5, live: true }),
      expect.objectContaining({ from: 'ai-api', to: 'ai-core', count: 1, live: false }),
    ]);
    expect(semantic.totalEntityCount).toBe(244);
    expect(semantic.renderTruncated).toBe(false);

    const raw = computeSemanticLayout(
      entities,
      [],
      [],
      [],
      new Set(),
      400,
      { moduleCandidates, moduleEdges, showRawFacts: true },
    );
    expect(raw.viewMode).toBe('facts');
    expect(raw.nodes).toHaveLength(244);
    expect(raw.nodes[0]?.id).toBe('e-0');
  });
});
