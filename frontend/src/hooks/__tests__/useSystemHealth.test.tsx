import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { healthApi, type HealthResponse } from '../../api/endpoints';
import { useSystemHealth } from '../useSystemHealth';

vi.mock('../../api/endpoints', () => ({
  healthApi: {
    get: vi.fn(),
  },
}));

function wrapper(client: QueryClient) {
  return function Provider({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

const healthy: HealthResponse = {
  status: 'ok',
  version: '0.1.0',
  workspace: 'D:\\workspace',
  db: 'ok',
  uptime_seconds: 10,
  events_subscribers: 1,
  observability: {
    mode: 'local_langfuse',
    status: 'ready',
    pending_count: 0,
    last_error_code: null,
  },
};

describe('useSystemHealth', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.mocked(healthApi.get).mockResolvedValue(healthy);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('loads health immediately and polls every five seconds', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { result } = renderHook(() => useSystemHealth(), {
      wrapper: wrapper(client),
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(healthApi.get).toHaveBeenCalledTimes(1);
    expect(result.current.data).toEqual(healthy);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_999);
    });
    expect(healthApi.get).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(healthApi.get).toHaveBeenCalledTimes(2);
  });
});
