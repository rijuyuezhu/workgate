import { dataService, getNativePendingAction, resolveNativeAction } from 'librechat-data-provider';
import { submitToolApproval, submitAskAnswer } from './mutations';
import type { Agents } from 'librechat-data-provider';

jest.mock('librechat-data-provider', () => ({
  ...jest.requireActual('librechat-data-provider'),
  dataService: { getConversationGeneration: jest.fn() },
  getNativePendingAction: jest.fn(),
  resolveNativeAction: jest.fn(),
}));

const fields = { conversationId: 'chat', generationCreatedAt: 123 };
const pending = (type: 'tool_approval' | 'ask_user_question') =>
  ({
    pendingAction: { actionId: 'action', runId: 'run', conversationId: 'chat', payload: { type } },
  }) as { pendingAction: Agents.PendingAction };

beforeEach(() => {
  jest.resetAllMocks();
  jest.mocked(dataService.getConversationGeneration).mockResolvedValue({
    active: true,
    status: 'requires_action',
    streamId: 'run',
    createdAt: 123,
  });
  jest.mocked(resolveNativeAction).mockResolvedValue({
    resolved: true,
    runId: 'run',
    streamId: 'run',
    conversationId: 'chat',
    userMessageId: 'user',
    responseMessageId: 'response',
    generationCreatedAt: 123,
    generationProtocolVersion: 2,
    status: 'running',
  });
});

test('submits the exact native approval claim, not upstream agent settings', async () => {
  jest.mocked(getNativePendingAction).mockResolvedValue(pending('tool_approval'));
  const decisions: Agents.ToolApprovalResolution[] = [
    { tool_call_id: 'tool', decision: 'approve' },
  ];
  await expect(
    submitToolApproval({ ...fields, actionId: 'action', decisions }),
  ).resolves.toMatchObject({ streamId: 'run', status: 'resuming' });
  expect(resolveNativeAction).toHaveBeenCalledWith('run', {
    type: 'tool_approval',
    actionId: 'action',
    resolutions: decisions,
  });
});

test('submits batched question answers only to the exact pending action', async () => {
  jest.mocked(getNativePendingAction).mockResolvedValue(pending('ask_user_question'));
  await submitAskAnswer({ ...fields, actionId: 'action', answers: { q1: 'yes' } });
  expect(resolveNativeAction).toHaveBeenCalledWith('run', {
    type: 'ask_user_question',
    actionId: 'action',
    answers: { q1: 'yes' },
  });
});

test('rejects stale generation and mismatched pending claim without a mutation', async () => {
  await expect(
    submitAskAnswer({ ...fields, generationCreatedAt: 122, actionId: 'action', answer: 'yes' }),
  ).rejects.toThrow('generation changed');
  jest.mocked(getNativePendingAction).mockResolvedValue(pending('tool_approval'));
  await expect(submitAskAnswer({ ...fields, actionId: 'action', answer: 'yes' })).rejects.toThrow(
    'pending action changed',
  );
  expect(resolveNativeAction).not.toHaveBeenCalled();
});
