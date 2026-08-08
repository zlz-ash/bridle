import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { toTurnSubmissionFailure } from '../turnSubmissionFailure';

type FailureCase = {
  name: string;
  error: ApiError;
  summary: string;
  retryable?: boolean;
  attempts?: number;
};

const failureCases: FailureCase[] = [
  {
    name: 'outer 502 with upstream 401',
    error: new ApiError('fixed backend message', 'upstream_provider_error', 502, {
      upstream_status: 401,
      retryable: false,
      attempts: 1,
    }),
    summary: '上游服务认证失败，请检查服务配置。',
    retryable: false,
    attempts: 1,
  },
  {
    name: 'upstream 429 exhausted',
    error: new ApiError('fixed backend message', 'upstream_provider_error', 503, {
      upstream_status: 429,
      retryable: true,
      attempts: 3,
    }),
    summary: '上游服务请求过于频繁，请稍后再试。',
    retryable: true,
    attempts: 3,
  },
  {
    name: 'upstream 503 exhausted',
    error: new ApiError('fixed backend message', 'upstream_provider_error', 503, {
      upstream_status: 503,
      retryable: true,
      attempts: 4,
    }),
    summary: '上游服务暂时不可用，请稍后再试。',
    retryable: true,
    attempts: 4,
  },
  {
    name: 'upstream timeout',
    error: new ApiError('fixed backend message', 'upstream_timeout', 504, {
      retryable: true,
      attempts: 4,
    }),
    summary: '上游服务响应超时，请稍后再试。',
    retryable: true,
    attempts: 4,
  },
  {
    name: 'invalid schema',
    error: new ApiError('fixed backend message', 'invalid_schema', 502, {
      retryable: false,
      attempts: 1,
    }),
    summary: '上游服务返回了无效响应。',
    retryable: false,
    attempts: 1,
  },
  {
    name: 'interrupted unknown',
    error: new ApiError('fixed backend message', 'interrupted_unknown', 502, {
      retryable: false,
      attempts: 1,
    }),
    summary: '提交结果暂不确定，请先确认会话状态。',
    retryable: false,
    attempts: 1,
  },
  {
    name: 'axios cancellation',
    error: new ApiError('raw cancellation message', 'request_cancelled', 0),
    summary: '提交已取消，草稿已保留。',
  },
  {
    name: 'response-less network failure',
    error: new ApiError('raw network message', 'network_error', 0),
    summary: '网络连接失败，请检查网络。',
  },
  {
    name: 'unknown rejection',
    error: new ApiError('raw unknown message', 'unknown_error', 0),
    summary: '请求提交失败，请稍后再试。',
  },
];

describe('toTurnSubmissionFailure', () => {
  it.each(failureCases)('$name uses stable copy and backend retry facts', ({
    error,
    summary,
    retryable,
    attempts,
  }) => {
    const failure = toTurnSubmissionFailure(error);

    expect(failure.summary).toBe(summary);
    expect(failure.retryable).toBe(retryable);
    expect(failure.attempts).toBe(attempts);
  });

  it('does not infer retry facts from HTTP status when backend details omit them', () => {
    const failure = toTurnSubmissionFailure(new ApiError(
      'fixed backend message',
      'upstream_provider_error',
      503,
      { upstream_status: 503 },
    ));

    expect(failure.retryable).toBeUndefined();
    expect(failure.attempts).toBeUndefined();
  });

  it('ignores malformed retry facts instead of coercing them', () => {
    const failure = toTurnSubmissionFailure(new ApiError(
      'fixed backend message',
      'upstream_provider_error',
      503,
      {
        upstream_status: 503,
        retryable: 'true',
        attempts: '3',
      },
    ));

    expect(failure.retryable).toBeUndefined();
    expect(failure.attempts).toBeUndefined();
  });

  it('does not expose upstream body credentials headers or raw error messages', () => {
    const failure = toTurnSubmissionFailure(new ApiError(
      'Authorization: Bearer sk-message-secret',
      'upstream_provider_error',
      503,
      {
        upstream_status: 503,
        retryable: true,
        attempts: 2,
        body: 'raw-provider-body-secret',
        api_key: 'sk-details-secret',
        Authorization: 'Bearer sk-header-secret',
      },
    ));
    const serialized = JSON.stringify(failure);

    expect(serialized).not.toContain('raw-provider-body-secret');
    expect(serialized).not.toContain('sk-message-secret');
    expect(serialized).not.toContain('sk-details-secret');
    expect(serialized).not.toContain('sk-header-secret');
    expect(serialized).not.toContain('Authorization');
  });
});
