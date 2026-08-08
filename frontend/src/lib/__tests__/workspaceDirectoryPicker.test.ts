import { describe, it, expect, vi } from 'vitest';

const { pickDirectory } = vi.hoisted(() => ({
  pickDirectory: vi.fn(),
}));

vi.mock('../../api/endpoints', () => ({
  projectsApi: { pickDirectory },
}));

import { pickWorkspaceDirectory } from '../workspaceDirectoryPicker';

describe('pickWorkspaceDirectory', () => {
  it('delegates local absolute-path selection to the backend host', async () => {
    pickDirectory.mockResolvedValue({
      status: 'picked',
      name: 'demo',
      path: 'D:/work/demo',
    });
    Object.defineProperty(window, 'showDirectoryPicker', {
      configurable: true,
      value: vi.fn().mockResolvedValue({ name: 'ignored' }),
    });

    await expect(pickWorkspaceDirectory()).resolves.toEqual({
      status: 'picked',
      name: 'demo',
      path: 'D:/work/demo',
    });
    expect(pickDirectory).toHaveBeenCalledTimes(1);
  });
});
