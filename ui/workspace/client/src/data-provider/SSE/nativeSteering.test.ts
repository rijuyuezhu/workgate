import { dataService, mutateNativeSteering } from 'librechat-data-provider';
import { steerMessage, armSteerMessage, cancelSteerMessage } from './mutations';

jest.mock('librechat-data-provider', () => ({
  ...jest.requireActual('librechat-data-provider'),
  dataService: { getConversationGeneration: jest.fn() },
  mutateNativeSteering: jest.fn(),
}));
const fields = { conversationId: 'chat', generationCreatedAt: 123 };
beforeEach(() => {
  jest.resetAllMocks();
  jest.mocked(dataService.getConversationGeneration).mockResolvedValue({
    active: true,
    streamId: 'run',
    createdAt: 123,
    status: 'running',
  });
  jest.mocked(mutateNativeSteering).mockResolvedValue({ status: 'queued' });
});
test('enqueue uses exact durable run, stable receipt and attachment IDs', async () => {
  await steerMessage({
    ...fields,
    clientSteerId: 'stable',
    text: 'next',
    files: [{ file_id: 'file', filepath: '/local' }],
  });
  expect(mutateNativeSteering).toHaveBeenCalledWith('run', 'enqueue', {
    ...fields,
    clientSteerId: 'stable',
    text: 'next',
    files: [{ file_id: 'file' }],
  });
});
test('arm and cancel use exact run and steer identity', async () => {
  await armSteerMessage({ ...fields, steerId: 'steer' });
  await cancelSteerMessage({ ...fields, steerId: 'steer' });
  expect(mutateNativeSteering).toHaveBeenNthCalledWith(1, 'run', 'arm', {
    ...fields,
    steerId: 'steer',
  });
  expect(mutateNativeSteering).toHaveBeenNthCalledWith(2, 'run', 'cancel', {
    ...fields,
    steerId: 'steer',
  });
});
test('missing or stale epochs fail without a mutation', async () => {
  await expect(steerMessage({ conversationId: 'chat', text: 'next' })).rejects.toMatchObject({
    response: { status: 409, data: { code: 'RUN_REPLACED' } },
  });
  await expect(
    cancelSteerMessage({ ...fields, generationCreatedAt: 122, steerId: 'steer' }),
  ).rejects.toMatchObject({ response: { status: 409, data: { code: 'RUN_REPLACED' } } });
  expect(mutateNativeSteering).not.toHaveBeenCalled();
});
