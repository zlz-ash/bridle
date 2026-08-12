import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { RightInspector } from '../RightInspector';
import type { MapArbitrationItem } from '../../../api/types';

function arbitrationItems(count: number): MapArbitrationItem[] {
  return Array.from({ length: count }, (_, index) => ({
    id: `objection-${index + 1}`,
    objection_type: `地图待确认 ${index + 1}`,
    status: 'pending',
    related_node_ids: [],
    evidence: { summary: `证据 ${index + 1}` },
    suggested_resolution: {},
    created_at: '2026-08-09T00:00:00Z',
    resolved_at: null,
  }));
}

describe('RightInspector arbitration pagination', () => {
  it('renders at most 30 arbitration cards and pages through the queue', () => {
    render(
      <RightInspector
        open
        tab="Issues"
        setTab={vi.fn()}
        width={420}
        setWidth={vi.fn()}
        node={null}
        workspaceLabel="H11"
        pendingArbitration={arbitrationItems(883)}
      />,
    );

    expect(screen.getAllByRole('button', { name: '接受地图注释' })).toHaveLength(30);
    expect(screen.getByText('地图待确认 1')).not.toBeNull();
    expect(screen.queryByText('地图待确认 31')).toBeNull();
    expect(screen.getByText('1 / 30')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '下一页地图注释' }));

    expect(screen.getAllByRole('button', { name: '接受地图注释' })).toHaveLength(30);
    expect(screen.queryByText('地图待确认 1')).toBeNull();
    expect(screen.getByText('地图待确认 31')).not.toBeNull();
    expect(screen.getByText('2 / 30')).not.toBeNull();
  });
});
