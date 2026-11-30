import React from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RecoilRoot, useRecoilValue } from 'recoil';
import { getDefaultStore } from 'jotai';
import { MemoryRouter } from 'react-router-dom';
import {
  dataService,
  QueryKeys,
  getNativePendingAction,
  getNativePendingSteers,
  getNativeSteeringRecovery,
} from 'librechat-data-provider';
import type { Agents, NativeGeneration, TMessage, TSubmission } from 'librechat-data-provider';
import useNativeSSE from './useNativeSSE';
import { setSessionPrincipal } from '~/utils/session';
import { NativeGenerationError } from 'librechat-data-provider';
import type { QueuedMessage } from '~/store/families';
import { contextSnapshotFamily } from '~/store/usage';
import store from '~/store';
import { pendingApprovalActionFamily } from '~/components/Chat/approval/state';
import { subscribeNativeRun } from './nativeSubscription';
import type { NativeSubscriptionCallbacks } from './nativeSubscription';

jest.mock('~/hooks/AuthContext', () => ({ useAuthContext: () => ({ isAuthenticated: true }) }));
jest.mock('@librechat/client', () => ({ useToastContext: () => ({ showToast: jest.fn() }) }));
jest.mock('~/hooks/useLocalize', () => ({ __esModule: true, default: () => (key: string) => key }));
jest.mock('~/store', () => {
  const { atomFamily } = jest.requireActual('recoil');
  return {
    __esModule: true,
    default: {
      submissionByIndex: atomFamily({ key: 'nativeTestSubmission', default: null }),
      showStopButtonByIndex: atomFamily({ key: 'nativeTestStop', default: false }),
      activeRunFamily: atomFamily({ key: 'nativeTestRun', default: null }),
      runEndByIndex: atomFamily({ key: 'nativeTestRunEnd', default: null }),
      queuedMessagesByConvoId: atomFamily({ key: 'nativeTestQueued', default: [] }),
      appliedSteerIdsByConvoId: atomFamily({ key: 'nativeTestAppliedSteers', default: [] }),
      acceptedSteerClientIdsByConvoId: atomFamily({ key: 'nativeTestAcceptedSteers', default: [] }),
      pendingSteersByConvoId: atomFamily({ key: 'nativeTestPendingSteers', default: [] }),
      activeGenerationCreatedAtByConvoId: atomFamily({ key: 'nativeTestEpoch', default: null }),
      activeGenerationProtocolVersionByConvoId: atomFamily({
        key: 'nativeTestProtocol',
        default: 1,
      }),
    },
  };
});
jest.mock('./nativeSubscription', () => ({ subscribeNativeRun: jest.fn() }));
jest.mock('librechat-data-provider', () => ({
  ...jest.requireActual('librechat-data-provider'),
  dataService: { getConversationGeneration: jest.fn() },
  getNativePendingAction: jest.fn(),
  getNativePendingSteers: jest.fn(),
  getNativeSteeringRecovery: jest.fn(),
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
const submission = {
  conversation: { conversationId: 'chat' },
  messages: [],
  clientRequestId: 'stable',
} as unknown as TSubmission;

function setup(initial: TSubmission | null, route = 'chat') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, cacheTime: Infinity } },
  });
  const helpers = {
    setMessages: jest.fn(),
    setIsSubmitting: jest.fn(),
    setConversation: jest.fn(),
  };
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <RecoilRoot>
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>{children}</MemoryRouter>
      </QueryClientProvider>
    </RecoilRoot>
  );
  let queue: QueuedMessage[] = [];
  const hook = renderHook(
    ({ turn, routeId }) => {
      useNativeSSE(turn, routeId, helpers, 0, true);
      queue = useRecoilValue(store.queuedMessagesByConvoId('chat'));
      return useRecoilValue(store.pendingSteersByConvoId('chat'));
    },
    {
      wrapper,
      initialProps: { turn: initial, routeId: route },
    },
  );
  return { ...hook, helpers, queryClient, getQueue: () => queue };
}

beforeEach(() => {
  jest.resetAllMocks();
  setSessionPrincipal('local-user');
  getDefaultStore().set(pendingApprovalActionFamily('chat'), null);
  getDefaultStore().set(contextSnapshotFamily('chat'), null);
  jest.mocked(getNativePendingAction).mockResolvedValue({ pendingAction: null });
  jest.mocked(getNativePendingSteers).mockResolvedValue({ pendingSteers: [] });
  jest.mocked(getNativeSteeringRecovery).mockResolvedValue({ leftoverSteers: [] });
  jest.mocked(dataService.getConversationGeneration).mockResolvedValue({ active: false });
});

test('mounts a submitted turn, writes the exact conversation cache and settles', async () => {
  jest.mocked(subscribeNativeRun).mockImplementation(async (_source, _signal, callbacks) => {
    callbacks.onAdmitted(generation, [user]);
    callbacks.onMessages([user]);
    return generation;
  });
  const { helpers, queryClient, unmount } = setup(submission);
  await waitFor(() => expect(helpers.setIsSubmitting).toHaveBeenLastCalledWith(false));
  expect(subscribeNativeRun).toHaveBeenCalledTimes(1);
  expect(jest.mocked(subscribeNativeRun).mock.calls[0][0]).toEqual({ submission });
  expect(queryClient.getQueryData([QueryKeys.messages, 'chat'])).toEqual([user]);
  unmount();
});

test('navigation cancels the observation and fences late messages without starting another turn', async () => {
  let signal: AbortSignal | undefined;
  let callbacks: NativeSubscriptionCallbacks | undefined;
  jest.mocked(subscribeNativeRun).mockImplementation(async (_source, observed, cb) => {
    signal = observed;
    callbacks = cb;
    cb.onAdmitted(generation, [user]);
    return new Promise((resolve) =>
      observed.addEventListener('abort', () => resolve(undefined), { once: true }),
    );
  });
  const { rerender, helpers, unmount } = setup(submission);
  await waitFor(() => expect(callbacks).toBeDefined());
  rerender({ turn: submission, routeId: 'other' });
  expect(signal?.aborted).toBe(true);
  const writes = helpers.setMessages.mock.calls.length;
  act(() => callbacks?.onMessages([{ ...user, text: 'late' }]));
  expect(helpers.setMessages).toHaveBeenCalledTimes(writes);
  expect(subscribeNativeRun).toHaveBeenCalledTimes(1);
  unmount();
});

test('discovers and observes an existing run instead of posting a new turn', async () => {
  jest
    .mocked(dataService.getConversationGeneration)
    .mockResolvedValue({ active: true, streamId: 'run' });
  jest.mocked(subscribeNativeRun).mockImplementation(async (_source, signal, cb) => {
    cb.onAdmitted(generation, [user]);
    return new Promise((resolve) =>
      signal.addEventListener('abort', () => resolve(undefined), { once: true }),
    );
  });
  const { unmount } = setup(null);
  await waitFor(() => expect(subscribeNativeRun).toHaveBeenCalledTimes(1));
  expect(jest.mocked(subscribeNativeRun).mock.calls[0][0]).toEqual({
    runId: 'run',
    conversationId: 'chat',
  });
  unmount();
});

const action: Agents.PendingAction = {
  actionId: 'action',
  runId: 'run',
  streamId: 'chat',
  conversationId: 'chat',
  responseMessageId: 'response',
  createdAt: 123,
  payload: { type: 'ask_user_question', question: { question: 'Continue?' } },
};
const response: TMessage = {
  conversationId: 'chat',
  messageId: 'response',
  parentMessageId: 'user',
  isCreatedByUser: false,
  text: '',
  content: [],
};

test('hydrates a live native pending action and projects it only on its exact assistant', async () => {
  jest.mocked(getNativePendingAction).mockResolvedValue({ pendingAction: action });
  jest.mocked(subscribeNativeRun).mockImplementation(async (_source, signal, cb) => {
    cb.onAdmitted({ ...generation, status: 'requires_action' }, [user, response]);
    return new Promise((resolve) =>
      signal.addEventListener('abort', () => resolve(undefined), { once: true }),
    );
  });
  const { queryClient, unmount } = setup(submission);
  await waitFor(() =>
    expect(getDefaultStore().get(pendingApprovalActionFamily('chat'))).toEqual(action),
  );
  expect(getNativePendingAction).toHaveBeenCalledWith('run', expect.any(AbortSignal));
  const messages = queryClient.getQueryData<TMessage[]>([QueryKeys.messages, 'chat']);
  expect(messages?.[0]).toEqual(user);
  expect(messages?.[1].content?.[0]).toMatchObject({ type: 'ask_user_question' });
  unmount();
  expect(getDefaultStore().get(pendingApprovalActionFamily('chat'))).toBeNull();
});

test('never exposes a historical or mismatched journal action as actionable', async () => {
  jest
    .mocked(getNativePendingAction)
    .mockResolvedValue({ pendingAction: { ...action, runId: 'other' } });
  jest.mocked(subscribeNativeRun).mockImplementation(async (_source, signal, cb) => {
    cb.onAdmitted(generation, [user, response]);
    cb.onEvent?.({ event: 'on_pending_action', data: action }, generation);
    return new Promise((resolve) =>
      signal.addEventListener('abort', () => resolve(undefined), { once: true }),
    );
  });
  const { queryClient, unmount } = setup(submission);
  await waitFor(() => expect(getNativePendingAction).toHaveBeenCalledTimes(1));
  expect(getDefaultStore().get(pendingApprovalActionFamily('chat'))).toBeNull();
  expect(queryClient.getQueryData([QueryKeys.messages, 'chat'])).toEqual([user, response]);
  unmount();
});

test('applied native steer settles its chip even when the next receipt read fails', async () => {
  const steer = { steerId: 'server', clientSteerId: 'client', text: 'next', createdAt: 10 };
  jest
    .mocked(getNativePendingSteers)
    .mockResolvedValueOnce({ pendingSteers: [steer] })
    .mockRejectedValue(new Error('offline'));
  let callbacks: NativeSubscriptionCallbacks | undefined;
  jest.mocked(subscribeNativeRun).mockImplementation(async (_source, signal, cb) => {
    callbacks = cb;
    cb.onAdmitted(generation, [user, response]);
    return new Promise((resolve) =>
      signal.addEventListener('abort', () => resolve(undefined), { once: true }),
    );
  });
  const { result, unmount } = setup(submission);
  await waitFor(() =>
    expect(result.current).toEqual([
      expect.objectContaining({ steerId: 'server', status: 'pending' }),
    ]),
  );
  act(() =>
    callbacks?.onEvent?.(
      {
        event: 'on_steer_applied',
        data: {
          conversationId: 'chat',
          responseMessageId: 'response',
          steerId: 'server',
          clientSteerId: 'client',
        },
      },
      generation,
    ),
  );
  await waitFor(() => expect(result.current).toEqual([]));
  unmount();
});

test('an empty legacy submission sentinel never admits a turn or crashes the composer', () => {
  const { unmount } = setup({} as TSubmission, 'new');
  expect(subscribeNativeRun).not.toHaveBeenCalled();
  unmount();
});

test('publishes confirmed context usage for the exact run and ignores late or foreign frames', async () => {
  let callbacks: NativeSubscriptionCallbacks | undefined;
  jest.mocked(subscribeNativeRun).mockImplementation(async (_source, signal, cb) => {
    callbacks = cb;
    cb.onAdmitted(generation, [user]);
    return new Promise((resolve) =>
      signal.addEventListener('abort', () => resolve(undefined), { once: true }),
    );
  });
  const { unmount } = setup(submission);
  await waitFor(() => expect(callbacks).toBeDefined());
  const data = {
    runId: 'run',
    provider: 'openai',
    model: 'test',
    providerInputTokens: 120,
    providerOutputTokens: 30,
    breakdown: {
      maxContextTokens: 0,
      instructionTokens: 0,
      systemMessageTokens: 0,
      dynamicInstructionTokens: 0,
      toolSchemaTokens: 0,
      summaryTokens: 0,
      toolCount: 0,
      messageCount: 2,
      messageTokens: 0,
      availableForMessages: 0,
    },
  };
  const frame = { event: 'on_context_usage', data };
  act(() => callbacks?.onEvent?.(frame, generation));
  expect(getDefaultStore().get(contextSnapshotFamily('chat'))).toEqual({
    ...data,
    anchorMessageId: 'response',
  });
  act(() =>
    callbacks?.onEvent?.(
      { ...frame, data: { ...data, runId: 'other', providerInputTokens: 99 } },
      generation,
    ),
  );
  expect(getDefaultStore().get(contextSnapshotFamily('chat'))?.providerInputTokens).toBe(120);
  act(() =>
    callbacks?.onEvent?.({ ...frame, data: { ...data, providerInputTokens: -1 } }, generation),
  );
  expect(getDefaultStore().get(contextSnapshotFamily('chat'))?.providerInputTokens).toBe(120);
  unmount();
  act(() =>
    callbacks?.onEvent?.({ ...frame, data: { ...data, providerInputTokens: 999 } }, generation),
  );
  expect(getDefaultStore().get(contextSnapshotFamily('chat'))?.providerInputTokens).toBe(120);
});

test('discovers a durable leftover after reload without resubscribing a terminal generation', async () => {
  jest.mocked(getNativeSteeringRecovery).mockResolvedValue({
    leftoverSteers: [
      {
        steerId: 'server',
        clientSteerId: 'client',
        text: 'later',
        createdAt: 1,
        runId: 'old-run',
        generationCreatedAt: 100,
        generationProtocolVersion: 2,
      },
    ],
  });
  const { result, unmount } = setup(null);
  await waitFor(() =>
    expect(result.current).toEqual([
      expect.objectContaining({
        nativeRunId: 'old-run',
        status: 'failed',
        nativeLeftover: true,
        nativeRecoveryVerified: true,
      }),
    ]),
  );
  expect(subscribeNativeRun).not.toHaveBeenCalled();
  unmount();
});

test.each([
  [409, 'rejected'],
  [429, 'uncertain'],
] as const)('preserves queued origin after admission failure %s', async (status, expected) => {
  const item = { id: 'queued', text: 'follow up', createdAt: 1, expectedPredecessorCreatedAt: 123 };
  const turn = { ...submission, queuedMessageOrigin: { item, beforeIds: [], afterIds: [] } };
  jest.mocked(subscribeNativeRun).mockRejectedValue(new NativeGenerationError(status, {}));
  const { getQueue, unmount } = setup(turn);
  await waitFor(() =>
    expect(getQueue()).toEqual([
      expect.objectContaining({
        id: 'queued',
        text: 'follow up',
        server: expect.objectContaining({ status: expected }),
      }),
    ]),
  );
  expect(getQueue()[0].expectedPredecessorCreatedAt).toBe(status === 409 ? undefined : 123);
  unmount();
});
