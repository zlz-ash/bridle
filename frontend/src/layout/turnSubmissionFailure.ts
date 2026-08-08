import type { ApiError } from '../api/client';

export type TurnSubmissionFailure = {
  summary: string;
  retryable?: boolean;
  attempts?: number;
};

function stableSummary(error: ApiError): string {
  const upstreamStatus = error.details?.upstream_status;
  if (error.code === 'request_cancelled') return '提交已取消，草稿已保留。';
  if (error.code === 'network_error') return '网络连接失败，请检查网络。';
  if (error.code === 'interrupted_unknown') return '提交结果暂不确定，请先确认会话状态。';
  if (error.code === 'upstream_timeout') return '上游服务响应超时，请稍后再试。';
  if (error.code === 'invalid_schema') return '上游服务返回了无效响应。';
  if (upstreamStatus === 401) return '上游服务认证失败，请检查服务配置。';
  if (upstreamStatus === 429) return '上游服务请求过于频繁，请稍后再试。';
  if (upstreamStatus === 503) return '上游服务暂时不可用，请稍后再试。';
  return '请求提交失败，请稍后再试。';
}

/** Map one normalized API error to a display-only whitelist without raw upstream text. */
export function toTurnSubmissionFailure(error: ApiError): TurnSubmissionFailure {
  const failure: TurnSubmissionFailure = { summary: stableSummary(error) };
  const retryable = error.details?.retryable;
  const attempts = error.details?.attempts;
  if (typeof retryable === 'boolean') failure.retryable = retryable;
  if (typeof attempts === 'number' && Number.isInteger(attempts) && attempts > 0) {
    failure.attempts = attempts;
  }
  return failure;
}
