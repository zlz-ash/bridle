import { AxiosError, CanceledError } from 'axios';
import { describe, expect, it } from 'vitest';
import { parseApiError } from '../client';

function responseError(status: number, data: unknown, message = 'raw transport failure') {
  const error = new AxiosError(message, 'ERR_BAD_RESPONSE');
  Object.defineProperty(error, 'response', {
    configurable: true,
    value: { status, data },
  });
  return error;
}

describe('parseApiError', () => {
  it('preserves backend retry facts from the final API envelope', () => {
    const parsed = parseApiError(responseError(502, {
      error: {
        code: 'upstream_provider_error',
        message: 'Upstream authentication failed',
        details: {
          upstream_status: 401,
          retryable: false,
          attempts: 1,
        },
      },
    }));

    expect(parsed.status).toBe(502);
    expect(parsed.code).toBe('upstream_provider_error');
    expect(parsed.details).toEqual({
      upstream_status: 401,
      retryable: false,
      attempts: 1,
    });
  });

  it('classifies axios cancellation separately from a network failure', () => {
    const parsed = parseApiError(new CanceledError('Authorization: Bearer sk-cancel-secret'));

    expect(parsed.code).toBe('request_cancelled');
    expect(parsed.status).toBe(0);
  });

  it('classifies a response-less axios failure as a network error', () => {
    const parsed = parseApiError(new AxiosError('connect ECONNREFUSED', AxiosError.ERR_NETWORK));

    expect(parsed.code).toBe('network_error');
    expect(parsed.status).toBe(0);
  });

  it('classifies a non-axios rejection as an unknown error', () => {
    const parsed = parseApiError(new Error('unexpected rejection'));

    expect(parsed.code).toBe('unknown_error');
    expect(parsed.status).toBe(0);
  });
});
