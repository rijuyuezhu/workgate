import React from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RecoilRoot } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import { dataService, QueryKeys } from 'librechat-data-provider';
import type { NativeGeneration, TMessage, TSubmission } from 'librechat-data-provider';
import useNativeSSE from './useNativeSSE';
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
  const hook = renderHook(({ turn, routeId }) => useNativeSSE(turn, routeId, helpers, 0, true), {
    wrapper,
    initialProps: { turn: initial, routeId: route },
  });
  return { ...hook, helpers, queryClient };
}

beforeEach(() => {
  jest.resetAllMocks();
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
