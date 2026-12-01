import * as service from '../src/data-service';
import request from '../src/request';
import { PermissionBits, ResourceType } from '../src/accessPermissions';
import type { AgentCreateParams } from '../src/types/agents';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn(), post: jest.fn(), patch: jest.fn(), delete: jest.fn() },
}));

const root = '/api/ui/chat/agents';
const native = { id: 'agent/id', name: 'Research', provider: 'openai', model: 'model', version: 2 };
const projected = { ...native, provider: 'openAI' };
beforeEach(() => jest.clearAllMocks());

test('projects the native built-in channel and keeps named channels exact', async () => {
  (request.get as jest.Mock)
    .mockResolvedValueOnce(native)
    .mockResolvedValueOnce({ ...native, provider: 'Lab Channel' });
  expect(await service.getAgentById({ agent_id: native.id })).toEqual(projected);
  expect(request.get).toHaveBeenLastCalledWith(root + '/agent%2Fid');
  expect(await service.getExpandedAgentById({ agent_id: native.id })).toEqual({
    ...native,
    provider: 'Lab Channel',
  });
  expect(request.get).toHaveBeenLastCalledWith(root + '/agent%2Fid');
});

test('creates and updates the owner resource and canonicalizes only the built-in channel', async () => {
  (request.post as jest.Mock).mockResolvedValue(native);
  (request.patch as jest.Mock).mockResolvedValue(native);
  const body = {
    name: 'Research',
    provider: 'openAI',
    model: 'model',
    model_parameters: { temperature: 0.4 },
  } as AgentCreateParams;
  expect(await service.createAgent(body)).toEqual(projected);
  expect(request.post).toHaveBeenLastCalledWith(root, { ...body, provider: 'openai' });
  expect(
    await service.updateAgent({ agent_id: native.id, data: { provider: 'Lab Channel' } }),
  ).toEqual(projected);
  expect(request.patch).toHaveBeenLastCalledWith(root + '/agent%2Fid', { provider: 'Lab Channel' });
  await service.deleteAgent({ agent_id: native.id });
  expect(request.delete).toHaveBeenLastCalledWith(root + '/agent%2Fid');
});

test('lists only owner resources with native cursors and supported filters', async () => {
  const response = { data: [native], object: 'list', has_more: true, after: 'next+' };
  (request.get as jest.Mock).mockResolvedValue(response);
  expect(
    await service.listAgents({
      requiredPermission: PermissionBits.VIEW,
      limit: 2,
      search: 'a+b',
      category: 'Research',
      cursor: 'next+',
    }),
  ).toEqual({ ...response, data: [projected] });
  const url = new URL((request.get as jest.Mock).mock.calls[0][0], 'https://workgate.example');
  expect(url.pathname).toBe(root);
  expect(Object.fromEntries(url.searchParams)).toEqual({
    limit: '2',
    search: 'a+b',
    category: 'Research',
    cursor: 'next+',
  });
  await expect(service.listAgents({ requiredPermission: PermissionBits.SHARE })).rejects.toThrow(
    'owner-scoped',
  );
  await expect(
    service.listAgents({ requiredPermission: PermissionBits.VIEW, promoted: 1 }),
  ).rejects.toThrow('owner-scoped');
  expect(request.get).toHaveBeenCalledTimes(1);
});

test('uses native revision indices and preserves duplicate response shape', async () => {
  (request.get as jest.Mock).mockResolvedValue([native]);
  (request.post as jest.Mock)
    .mockResolvedValueOnce(native)
    .mockResolvedValueOnce(native)
    .mockResolvedValueOnce({ agent: native, actions: [] });
  expect(await service.getAgentVersions({ agent_id: native.id })).toEqual([projected]);
  expect(request.get).toHaveBeenLastCalledWith(root + '/agent%2Fid/versions');
  expect(await service.revertAgentVersion({ agent_id: native.id, version_index: 1 })).toEqual(
    projected,
  );
  expect(request.post).toHaveBeenLastCalledWith(root + '/agent%2Fid/revert', { version_index: 1 });
  expect(await service.revertAgentVersion({ agent_id: native.id, version: 2 })).toEqual(projected);
  expect(request.post).toHaveBeenLastCalledWith(root + '/agent%2Fid/revert', { version: 2 });
  await expect(
    service.revertAgentVersion({ agent_id: native.id, version: 2, version_index: 1 }),
  ).rejects.toThrow('Exactly one');
  expect(await service.duplicateAgent({ agent_id: native.id })).toEqual({
    agent: projected,
    actions: [],
  });
  expect(request.post).toHaveBeenLastCalledWith(root + '/agent%2Fid/duplicate');
});

test('projects only native owner Agent effective permissions and fails closed', async () => {
  (request.get as jest.Mock).mockResolvedValueOnce({ ...native, isEditable: true });
  expect(await service.getEffectivePermissions(ResourceType.AGENT, native.id)).toEqual({
    permissionBits: PermissionBits.VIEW | PermissionBits.EDIT | PermissionBits.DELETE,
  });
  expect(request.get).toHaveBeenLastCalledWith(root + '/agent%2Fid');
  (request.get as jest.Mock).mockResolvedValueOnce({ ...native, isEditable: false });
  await expect(service.getEffectivePermissions(ResourceType.AGENT, native.id)).rejects.toThrow(
    'ownership mismatch',
  );
  (request.get as jest.Mock).mockResolvedValueOnce({ ...native, id: 'other', isEditable: true });
  await expect(service.getEffectivePermissions(ResourceType.AGENT, native.id)).rejects.toThrow(
    'identity',
  );
  (request.get as jest.Mock).mockRejectedValueOnce(new Error('denied'));
  await expect(service.getEffectivePermissions(ResourceType.AGENT, native.id)).rejects.toThrow(
    'denied',
  );
});

test('does not request legacy remote Agent ACLs', async () => {
  expect(await service.getEffectivePermissions(ResourceType.REMOTE_AGENT, native.id)).toEqual({
    permissionBits: 0,
  });
  expect(request.get).not.toHaveBeenCalled();
});
