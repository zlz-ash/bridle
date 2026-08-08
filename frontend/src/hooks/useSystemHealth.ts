import { useQuery } from '@tanstack/react-query';
import { healthApi } from '../api/endpoints';

export const SYSTEM_HEALTH_POLL_INTERVAL_MS = 5_000;

/** Poll the public health snapshot; the response contains only stable status facts. */
export function useSystemHealth() {
  return useQuery({
    queryKey: ['system-health'],
    queryFn: healthApi.get,
    refetchInterval: SYSTEM_HEALTH_POLL_INTERVAL_MS,
  });
}
