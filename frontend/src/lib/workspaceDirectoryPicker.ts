import { projectsApi } from '../api/endpoints';

export type PickedWorkspaceDirectory = {
  name: string;
  path: string;
};

export type PickWorkspaceDirectoryResult =
  | ({ status: 'picked' } & PickedWorkspaceDirectory)
  | { status: 'cancelled' };

export async function pickWorkspaceDirectory(): Promise<PickWorkspaceDirectoryResult> {
  const result = await projectsApi.pickDirectory();
  if (result.status === 'cancelled') {
    return { status: 'cancelled' };
  }
  return result;
}
