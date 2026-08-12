import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Layout } from '../computeLayout';
import { computeElkLayout } from '../elkLayout';

function graph(): Layout {
  return {
    lane: null,
    nodes: ['source', 'middle', 'target'].map((id, order) => ({
      id,
      plan_node_id: id,
      title: id,
      type: 'module',
      status: 'ready',
      x: 0,
      y: 0,
      w: 260,
      h: 104,
      raw: {
        id,
        title: id,
        node_type: 'module',
        order,
        depends_on: [],
        status: 'ready',
      },
    })),
    edges: [
      { from: 'source', to: 'middle', kind: 'flow' },
      { from: 'source', to: 'target', kind: 'flow' },
      { from: 'source', to: 'target', kind: 'flow', live: true },
      { from: 'middle', to: 'target', kind: 'flow' },
    ],
  };
}

function overlaps(
  left: { x: number; y: number; w: number; h: number },
  right: { x: number; y: number; w: number; h: number },
): boolean {
  return left.x < right.x + right.w
    && left.x + left.w > right.x
    && left.y < right.y + right.h
    && left.y + left.h > right.y;
}

describe('computeElkLayout', () => {
  beforeEach(() => {
    vi.spyOn(console, 'info').mockImplementation(() => undefined);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('places layered nodes without overlap and returns orthogonal edge points', async () => {
    const layout = await computeElkLayout(graph());
    const source = layout.nodes.find((node) => node.id === 'source')!;
    const middle = layout.nodes.find((node) => node.id === 'middle')!;
    const target = layout.nodes.find((node) => node.id === 'target')!;

    expect(source.x).toBeLessThan(middle.x);
    expect(middle.x).toBeLessThan(target.x);
    for (let index = 0; index < layout.nodes.length; index += 1) {
      for (let other = index + 1; other < layout.nodes.length; other += 1) {
        expect(overlaps(layout.nodes[index], layout.nodes[other])).toBe(false);
      }
    }
    expect(layout.edges.every((edge) => (edge.points?.length ?? 0) >= 2)).toBe(true);
  });
});
