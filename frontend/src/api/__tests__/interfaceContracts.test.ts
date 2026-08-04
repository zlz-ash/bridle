import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '../client';
import { projectMapApi } from '../endpoints';

describe('projectMapApi interface contracts', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('loads the interface-contract collection from the current route', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { items: [] } });

    await projectMapApi.interfaceContracts('project-1', 'confirmed');

    expect(get).toHaveBeenCalledWith('/projects/project-1/map/interface-contracts', {
      params: { status: 'confirmed' },
    });
  });
});
