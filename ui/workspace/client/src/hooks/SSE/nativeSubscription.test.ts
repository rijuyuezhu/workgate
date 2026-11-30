import type { NativeGeneration, TMessage, TSubmission } from 'librechat-data-provider';
import {
  dataService,
  followNativeGeneration,
  getNativeGeneration,
  nativeTurnFromSubmission,
  startNativeGeneration,
} from 'librechat-data-provider';
import { subscribeNativeRun } from './nativeSubscription';

jest.mock('librechat-data-provider', () => ({
  ...jest.requireActual('librechat-data-provider'),
  dataService: { getMessagesByConvoId: jest.fn() },
  followNativeGeneration: jest.fn(),
  getNativeGeneration: jest.fn(),
  nativeTurnFromSubmission: jest.fn(),
  startNativeGeneration: jest.fn(),
}));

const generation: NativeGeneration = {
  runId: 'run',
  streamId: 'run',
  conversationId: 'chat',
  userMessageId: 'user',
  responseMessageId: 'response',
  generationCreatedAt: 123,
  generationProtocolVersion: 2,
  status: 'running',
};
const user: TMessage = {
  conversationId: 'chat',
  messageId: 'user',
  parentMessageId: null,
  isCreatedByUser: true,
  text: 'Hello',
};
const final: TMessage = {
  conversationId: 'chat',
  messageId: 'response',
  parentMessageId: 'user',
  isCreatedByUser: false,
  text: 'Persisted',
};
const getHistory = jest.mocked(dataService.getMessagesByConvoId);
const callbacks = () => ({ onAdmitted: jest.fn(), onMessages: jest.fn(), onEvent: jest.fn() });

beforeEach(() => {
  jest.resetAllMocks();
  jest
    .mocked(nativeTurnFromSubmission)
    .mockReturnValue({ text: 'Hello', clientRequestId: 'stable', messageId: 'user' });
  jest.mocked(startNativeGeneration).mockResolvedValue(generation);
  jest.mocked(getNativeGeneration).mockResolvedValue(generation);
  getHistory.mockResolvedValueOnce([user]).mockResolvedValueOnce([user, final]);
  jest.mocked(followNativeGeneration).mockImplementation(async function* () {
    yield {
      id: '1',
      data: {
        event: 'on_message_delta',
        data: { id: 'response', delta: { content: { type: 'text', text: 'live' } } },
      },
    };
    yield { id: '2', data: { final: true } };
  });
});

test('admits ordinary turns then follows exact run and reconciles authoritative history', async () => {
  const cb = callbacks();
  const signal = new AbortController().signal;
  await subscribeNativeRun({ submission: {} as TSubmission }, signal, cb);
  expect(startNativeGeneration).toHaveBeenCalledWith(
    { text: 'Hello', clientRequestId: 'stable', messageId: 'user' },
    signal,
  );
  expect(followNativeGeneration).toHaveBeenCalledWith('run', signal);
  expect(cb.onAdmitted.mock.calls[0][1].map((message: TMessage) => message.messageId)).toEqual([
    'user',
    'response',
  ]);
  expect(cb.onMessages.mock.calls[0][0][1].text).toBe('live');
  expect(cb.onMessages).toHaveBeenLastCalledWith([user, final]);
});

test('navigation replay is read-only and cannot attach to another conversation', async () => {
  const cb = callbacks();
  const signal = new AbortController().signal;
  await subscribeNativeRun({ runId: 'run', conversationId: 'chat' }, signal, cb);
  expect(startNativeGeneration).not.toHaveBeenCalled();
  expect(getNativeGeneration).toHaveBeenCalledWith('run', signal);
  await expect(
    subscribeNativeRun({ runId: 'run', conversationId: 'other' }, signal, callbacks()),
  ).rejects.toThrow('identity mismatch');
});

test('retries an ambiguous admission with exactly the same request identity', async () => {
  jest.mocked(startNativeGeneration).mockRejectedValueOnce(new TypeError('network'));
  await subscribeNativeRun(
    { submission: {} as TSubmission },
    new AbortController().signal,
    callbacks(),
  );
  expect(startNativeGeneration).toHaveBeenCalledTimes(2);
  expect(jest.mocked(startNativeGeneration).mock.calls[0]).toEqual(
    jest.mocked(startNativeGeneration).mock.calls[1],
  );
});

test('does not replace persisted terminal history with a live placeholder', async () => {
  jest.mocked(getNativeGeneration).mockResolvedValue({ ...generation, status: 'complete' });
  getHistory.mockReset().mockResolvedValue([user, final]);
  const cb = callbacks();
  await subscribeNativeRun(
    { runId: 'run', conversationId: 'chat' },
    new AbortController().signal,
    cb,
  );
  expect(cb.onAdmitted).toHaveBeenCalledWith({ ...generation, status: 'complete' }, [user, final]);
  expect(followNativeGeneration).not.toHaveBeenCalled();
});

test('manual compaction verifies the server anchor without inventing a user message', async () => {
  const anchor = { ...final, messageId: 'anchor' };
  const compact = { ...generation, manualCompaction: true as const, userMessageId: 'anchor' };
  jest
    .mocked(nativeTurnFromSubmission)
    .mockReturnValue({
      text: '',
      compact: true,
      clientRequestId: 'stable',
      conversationId: 'chat',
      parentMessageId: 'anchor',
    });
  jest.mocked(startNativeGeneration).mockResolvedValue(compact);
  getHistory.mockReset();
  getHistory.mockResolvedValueOnce([user, anchor]).mockResolvedValueOnce([user, anchor, final]);
  const cb = callbacks();
  await subscribeNativeRun({ submission: {} as TSubmission }, new AbortController().signal, cb);
  expect(cb.onAdmitted.mock.calls[0][1][1]).toEqual(anchor);
  jest.mocked(startNativeGeneration).mockResolvedValue({ ...compact, manualCompaction: undefined });
  await expect(
    subscribeNativeRun(
      { submission: {} as TSubmission },
      new AbortController().signal,
      callbacks(),
    ),
  ).rejects.toThrow('identity mismatch');
});
