import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '../client';
import { projectMapApi, projectsApi } from '../endpoints';

describe('API interface contracts', () => {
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

  it('lets the user control how long the system directory picker stays open', async () => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({
      data: { status: 'cancelled', name: null, path: null },
    });

    await projectsApi.pickDirectory();

    expect(post).toHaveBeenCalledWith('/projects/pick-directory', {}, { timeout: 0 });
  });
});
