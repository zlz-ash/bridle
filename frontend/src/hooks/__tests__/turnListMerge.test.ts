import { describe, expect, it } from 'vitest';
import type { Turn } from '../../api/types';
import { mergeTurnList } from '../useTurnEvents';

function turn(
  turnId: string,
  createdAt: string,
  overrides: Partial<Turn> = {},
): Turn {
  return {
    turn_id: turnId,
    session_id: 'session-1',
    project_id: 'project-1',
    user_message_id: `message-${turnId}`,
    status: 'queued',
    attempt: 1,
    version: 1,
    snapshot_hash: `snapshot-${turnId}`,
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
    queued_at: createdAt,
    started_at: null,
    provider_started_at: null,
    waiting_child_at: null,
    finished_at: null,
    created_at: createdAt,
    updated_at: createdAt,
    ...overrides,
  };
}

describe('mergeTurnList', () => {
  it('keeps the authoritative full-list order when current contains only the latest turn', () => {
    const latest = turn('turn-a', '2026-08-01T00:00:05Z', { status: 'running', version: 2 });
    const full = [
      latest,
      turn('turn-b', '2026-08-01T00:00:04Z'),
      turn('turn-c', '2026-08-01T00:00:03Z'),
    ];

    expect(mergeTurnList([latest], full).map((item) => item.turn_id))
      .toEqual(['turn-a', 'turn-b', 'turn-c']);
  });

  it('inserts a current-only pending turn by stable descending recency', () => {
    const incoming = [
      turn('turn-a', '2026-08-01T00:00:05Z'),
      turn('turn-b', '2026-08-01T00:00:01Z'),
    ];
    const pending = turn('turn-pending', '2026-08-01T00:00:03Z');

    expect(mergeTurnList([pending], incoming).map((item) => item.turn_id))
      .toEqual(['turn-a', 'turn-pending', 'turn-b']);
  });

  it('keeps a newer terminal snapshot when the same incoming ID is stale', () => {
    const completed = turn('turn-a', '2026-08-01T00:00:05Z', {
      status: 'completed',
      version: 5,
      finished_at: '2026-08-01T00:00:06Z',
    });
    const stale = turn('turn-a', '2026-08-01T00:00:05Z', { status: 'running', version: 2 });

    expect(mergeTurnList([completed], [stale])).toEqual([completed]);
  });

  it('orders current-only ties by queued time and then turn ID descending', () => {
    const incoming = [
      turn('turn-a', '2026-08-01T00:00:05Z'),
      turn('turn-b', '2026-08-01T00:00:01Z'),
    ];
    const currentOnly = [
      turn('turn-x', '2026-08-01T00:00:03Z', { queued_at: '2026-08-01T00:00:03Z' }),
      turn('turn-z', '2026-08-01T00:00:03Z', { queued_at: '2026-08-01T00:00:04Z' }),
      turn('turn-y', '2026-08-01T00:00:03Z', { queued_at: '2026-08-01T00:00:03Z' }),
    ];

    expect(mergeTurnList(currentOnly, incoming).map((item) => item.turn_id))
      .toEqual(['turn-a', 'turn-z', 'turn-y', 'turn-x', 'turn-b']);
  });

  it('keeps every distinct turn exactly once across repeated full-list merges', () => {
    const pending = turn('turn-pending', '2026-08-01T00:00:03Z');
    const full = [
      turn('turn-a', '2026-08-01T00:00:05Z'),
      turn('turn-b', '2026-08-01T00:00:02Z'),
      turn('turn-c', '2026-08-01T00:00:01Z'),
    ];

    const once = mergeTurnList([pending], full);
    const twice = mergeTurnList(once, full);

    expect(twice.map((item) => item.turn_id))
      .toEqual(['turn-a', 'turn-pending', 'turn-b', 'turn-c']);
    expect(new Set(twice.map((item) => item.turn_id)).size).toBe(4);
  });
});
