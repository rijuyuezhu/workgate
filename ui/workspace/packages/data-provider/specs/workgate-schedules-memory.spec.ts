import * as service from '../src/data-service';
import request from '../src/request';
import type { TCreateSchedule } from '../src/types/schedules';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn(), post: jest.fn(), patch: jest.fn(), delete: jest.fn() },
}));

beforeEach(() => jest.clearAllMocks());

test('native schedules preserve creation idempotency, configuration revisions and run admission status', async () => {
  const root = '/api/ui/chat/schedules';
  const payload: TCreateSchedule = {
    name: 'Review',
    prompt: 'Review the logs',
    agent_id: 'agent_1',
    cadence: { frequency: 'daily', hour: 10, minute: 0 },
    timezone: 'Asia/Shanghai',
    target: 'new',
    enabled: true,
    clientRequestId: 'request-id',
  };
  const claimed = { scheduleId: 's', conversationId: 'c', runId: 'r', status: 'claimed' };
  (request.post as jest.Mock).mockResolvedValueOnce({ id: 's' }).mockResolvedValueOnce(claimed);
  await service.getSchedules();
  expect(request.get).toHaveBeenLastCalledWith(root);
  await service.getSchedule('s');
  expect(request.get).toHaveBeenLastCalledWith(root + '/s');
  expect(await service.createSchedule(payload)).toEqual({ id: 's' });
  expect(request.post).toHaveBeenLastCalledWith(root, payload);
  await service.updateSchedule('s', { enabled: false, expectedConfigRevision: 3 });
  expect(request.patch).toHaveBeenLastCalledWith(root + '/s', {
    enabled: false,
    expectedConfigRevision: 3,
  });
  expect(await service.runScheduleNow('s')).toEqual(claimed);
  expect(request.post).toHaveBeenLastCalledWith(root + '/s/run', {});
  await service.deleteSchedule('s');
  expect(request.delete).toHaveBeenLastCalledWith(root + '/s');
});

test('memory reads and mutations preserve Agent partition and stable record identity', async () => {
  const root = '/api/ui/chat/memories';
  await service.getMemories();
  expect(request.get).toHaveBeenLastCalledWith(root);
  const data = { key: 'style', value: 'Concise', agentId: 'agent+1' };
  await service.createMemory(data);
  expect(request.post).toHaveBeenLastCalledWith(root, data);
  await service.updateMemoryById('entry', 'New', 'style', 'agent+1');
  expect(request.patch).toHaveBeenLastCalledWith(root + '/id/entry?agentId=agent%2B1', {
    value: 'New',
    key: 'style',
  });
  await service.deleteMemoryById('entry', 'agent+1');
  expect(request.delete).toHaveBeenLastCalledWith(root + '/id/entry?agentId=agent%2B1');
  await service.updateMemory('renamed', 'new', 'old key');
  expect(request.patch).toHaveBeenLastCalledWith(root + '/old%20key', {
    key: 'renamed',
    value: 'new',
  });
  await service.deleteMemory('renamed');
  expect(request.delete).toHaveBeenLastCalledWith(root + '/renamed');
});

test('memory preference result reflects the native returned value and exact owner', async () => {
  const owner = 'alice+lab';
  const url = '/api/ui/chat/memories/preferences?owner=alice%2Blab';
  (request.get as jest.Mock).mockResolvedValueOnce({ available: true, memories: true });
  expect(await service.getMemoryPreferences(owner)).toEqual({ available: true, memories: true });
  expect(request.get).toHaveBeenLastCalledWith(url);
  (request.patch as jest.Mock).mockResolvedValue({ available: true, memories: false });
  expect(await service.updateMemoryPreferences(owner, { memories: false })).toEqual({
    available: true,
    memories: false,
  });
  expect(request.patch).toHaveBeenLastCalledWith(url, { memories: false });
});
