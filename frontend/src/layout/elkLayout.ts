import type { Layout, LaidOutEdge, LaidOutNode } from './computeLayout';

type ElkPoint = { x?: number; y?: number };
type ElkSection = {
  startPoint?: ElkPoint;
  bendPoints?: ElkPoint[];
  endPoint?: ElkPoint;
};
type ElkChild = { id?: string; x?: number; y?: number };
type ElkEdge = { id?: string; sections?: ElkSection[] };
type ElkResult = { children?: ElkChild[]; edges?: ElkEdge[] };

const X_OFFSET = 30;
const Y_OFFSET = 62;
const CACHE_LIMIT = 24;
const layoutCache = new Map<string, Promise<Layout>>();

function signature(layout: Layout): string {
  const nodes = layout.nodes
    .map((node) => `${node.id}:${node.w}x${node.h}`)
    .sort()
    .join('|');
  const edges = layout.edges
    .map((edge) => `${edge.from}>${edge.to}:${edge.live ? 1 : 0}:${edge.count ?? 1}`)
    .sort()
    .join('|');
  return `${nodes}::${edges}`;
}

function boundedPoint(point: ElkPoint | undefined): { x: number; y: number } | null {
  if (!point || typeof point.x !== 'number' || typeof point.y !== 'number') return null;
  return { x: point.x + X_OFFSET, y: point.y + Y_OFFSET };
}

function routedPoints(section: ElkSection | undefined): Array<{ x: number; y: number }> | undefined {
  if (!section) return undefined;
  const points = [
    boundedPoint(section.startPoint),
    ...(section.bendPoints ?? []).map(boundedPoint),
    boundedPoint(section.endPoint),
  ].filter((point): point is { x: number; y: number } => point !== null);
  return points.length >= 2 ? points : undefined;
}

function trimCache(): void {
  while (layoutCache.size > CACHE_LIMIT) {
    const oldest = layoutCache.keys().next().value as string | undefined;
    if (!oldest) return;
    layoutCache.delete(oldest);
  }
}

/** Arrange the current visible graph with ELK; layout input exits as stable node and edge geometry. */
export function computeElkLayout(layout: Layout): Promise<Layout> {
  if (layout.nodes.length < 2) return Promise.resolve(layout);
  const key = signature(layout);
  const cached = layoutCache.get(key);
  if (cached) return cached;

  const pending = (async () => {
    const started = performance.now();
    console.info('[map-layout]', {
      action: 'elk.layout',
      status: 'started',
      nodeCount: layout.nodes.length,
      edgeCount: layout.edges.length,
    });
    try {
      const module = await import('elkjs/lib/elk.bundled.js');
      const ELK = module.default;
      const elk = new ELK();
      const graphEdges = layout.edges.map((edge, index) => {
        const id = `edge:${index}:${edge.from}:${edge.to}`;
        return { id, sources: [edge.from], targets: [edge.to] };
      });
      const result = await elk.layout({
        id: 'root',
        layoutOptions: {
          'elk.algorithm': 'layered',
          'elk.direction': 'RIGHT',
          'elk.edgeRouting': 'ORTHOGONAL',
          'elk.spacing.nodeNode': '48',
          'elk.layered.spacing.nodeNodeBetweenLayers': '110',
          'elk.layered.cycleBreaking.strategy': 'GREEDY',
          'elk.layered.nodePlacement.strategy': 'BRANDES_KOEPF',
        },
        children: layout.nodes.map((node) => ({
          id: node.id,
          width: node.w,
          height: node.h,
        })),
        edges: graphEdges,
      }) as ElkResult;
      const positionById = new Map(
        (result.children ?? []).flatMap((child) => (
          child.id && typeof child.x === 'number' && typeof child.y === 'number'
            ? [[child.id, { x: child.x + X_OFFSET, y: child.y + Y_OFFSET }] as const]
            : []
        )),
      );
      const nodes: LaidOutNode[] = layout.nodes.map((node) => {
        const position = positionById.get(node.id);
        return position ? { ...node, ...position } : node;
      });
      const routeById = new Map<string, Array<{ x: number; y: number }> | undefined>();
      for (const edge of result.edges ?? []) {
        if (!edge.id) continue;
        routeById.set(edge.id, routedPoints(edge.sections?.[0]));
      }
      const edges = layout.edges.map((edge, index) => ({
        ...edge,
        points: routeById.get(`edge:${index}:${edge.from}:${edge.to}`),
      }));
      console.info('[map-layout]', {
        action: 'elk.layout',
        status: 'completed',
        nodeCount: nodes.length,
        edgeCount: edges.length,
        durationMs: Math.round(performance.now() - started),
      });
      return { ...layout, nodes, edges };
    } catch (error) {
      console.warn('[map-layout]', {
        action: 'elk.layout',
        status: 'failed',
        nodeCount: layout.nodes.length,
        edgeCount: layout.edges.length,
        errorCode: error instanceof Error ? error.name : 'unknown_error',
        durationMs: Math.round(performance.now() - started),
      });
      throw error;
    }
  })();
  layoutCache.set(key, pending);
  void pending.catch(() => {
    if (layoutCache.get(key) === pending) layoutCache.delete(key);
  });
  trimCache();
  return pending;
}
