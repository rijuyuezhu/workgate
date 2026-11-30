import * as service from '../src/data-service';
import request from '../src/request';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn() },
}));

beforeEach(() => jest.clearAllMocks());

test('active-job list keeps conversation IDs, not run IDs', async () => {
  (request.get as jest.Mock).mockResolvedValue({ activeJobIds: ['chat-1'] });
  expect(await service.getActiveJobs()).toEqual({ activeJobIds: ['chat-1'] });
  expect(request.get).toHaveBeenCalledWith('/api/ui/chat/generations/active');
});

test.each(['running', 'requires_action', 'complete', 'error', 'aborted', 'interrupted'])(
  'preserves the exact native run identity and %s status',
  async (status) => {
    (request.get as jest.Mock).mockResolvedValue({
      generation: {
        runId: 'run-1',
        conversationId: 'chat+1',
        userMessageId: 'user-1',
        responseMessageId: 'response-1',
        generationCreatedAt: 123,
        generationProtocolVersion: 2,
        status,
      },
    });
    expect(await service.getConversationGeneration('chat+1')).toEqual({
      active: status === 'running' || status === 'requires_action',
      streamId: 'run-1',
      userMessageId: 'user-1',
      responseMessageId: 'response-1',
      createdAt: 123,
      generationProtocolVersion: 2,
      status,
    });
    expect(request.get).toHaveBeenCalledWith('/api/ui/chat/generations/conversation/chat%2B1');
  },
);

test('empty owned conversation is inactive, but mismatched identities are errors', async () => {
  (request.get as jest.Mock)
    .mockResolvedValueOnce({ generation: null })
    .mockResolvedValueOnce({ generation: { conversationId: 'other' } });
  expect(await service.getConversationGeneration('chat')).toEqual({ active: false });
  await expect(service.getConversationGeneration('chat')).rejects.toThrow('identity mismatch');
});
