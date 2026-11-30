import type { NativeGeneration, TMessage } from 'librechat-data-provider';
import { nativeMessages, nativeDelta } from './nativeMessage';
import { filterAttachmentsForPart } from '~/utils/map';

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
const delta = (id: string, type: 'text' | 'think', value: string) => ({
  event: type === 'text' ? 'on_message_delta' : 'on_reasoning_delta',
  data: { id, delta: { content: { type, [type]: value } } },
});

test('uses durable message identities and resets only this response on replay', () => {
  const prior = { ...user, messageId: 'prior' };
  const optimistic = { ...user, messageId: 'user_', isCreatedByUser: false };
  const initial = nativeMessages(generation, [prior, user, optimistic]);
  expect(initial.map((message) => message.messageId)).toEqual(['prior', 'user', 'response']);
  expect(initial[2]).toMatchObject({ parentMessageId: 'user', content: [], text: '' });
  const live = nativeDelta(generation, initial, delta('response', 'text', 'a'));
  expect(nativeMessages(generation, live)).toEqual(initial);
});

test('merges ordered native text and reasoning without accepting another run response', () => {
  let messages = nativeMessages(generation, [user]);
  for (const frame of [
    delta('response', 'think', 'a'),
    delta('response', 'think', 'b'),
    delta('other', 'text', 'wrong'),
    delta('response', 'text', 'c'),
    delta('response', 'text', 'd'),
    delta('response', 'think', 'e'),
  ])
    messages = nativeDelta(generation, messages, frame);
  expect(messages[1]).toMatchObject({
    text: 'cd',
    content: [
      { type: 'think', think: 'ab' },
      { type: 'text', text: 'cd', phase: 'final_answer' },
      { type: 'think', think: 'e' },
    ],
  });
});

test('applied steers form an ordered public content boundary and never duplicate', () => {
  let messages = nativeMessages(generation, [user]);
  messages = nativeDelta(generation, messages, delta('response', 'text', 'before'));
  const frame = {
    event: 'on_steer_applied',
    data: {
      conversationId: 'chat',
      responseMessageId: 'response',
      steerId: 'steer-1',
      part: { type: 'steer', steer: 'next', steerId: 'steer-1' },
      index: 1,
    },
  };
  messages = nativeDelta(generation, messages, frame);
  messages = nativeDelta(generation, messages, frame);
  messages = nativeDelta(generation, messages, delta('response', 'text', 'after'));
  expect(messages[1].content).toEqual([
    { type: 'text', text: 'before', phase: 'final_answer' },
    { type: 'steer', steer: 'next', steerId: 'steer-1' },
    { type: 'text', text: 'after', phase: 'final_answer' },
  ]);
  expect(
    nativeDelta(generation, messages, {
      ...frame,
      data: { ...frame.data, conversationId: 'other' },
    }),
  ).toBe(messages);
});

test('upserts an exact native publication without accepting foreign or non-native locators', () => {
  const initial = nativeMessages(generation, [user]);
  const data = {
    file_id: 'file-1',
    filename: 'report.txt',
    type: 'text/plain',
    filepath: '/api/ui/chat/files/download/file-1',
    messageId: generation.responseMessageId,
    conversationId: generation.conversationId,
    toolCallId: 'tool-1',
    stepId: 'native:1:0',
    source: 'local',
    status: 'pending',
  };
  const frame = { event: 'attachment', data };
  let messages = nativeDelta(generation, initial, frame);
  expect(messages[0]).toEqual(initial[0]);
  expect(messages[1].attachments).toEqual([data]);
  const ready = { ...data, status: 'ready', text: 'Report' };
  messages = nativeDelta(generation, messages, { ...frame, data: ready });
  expect(messages[1].attachments).toEqual([ready]);
  expect(filterAttachmentsForPart(messages[1].attachments, undefined, 'native:1:0')).toEqual([
    ready,
  ]);
  expect(filterAttachmentsForPart(messages[1].attachments, undefined, 'native:2:0')).toEqual([]);
  expect(nativeDelta(generation, messages, { ...frame, data: { ...data, stepId: 42 } })).toBe(
    messages,
  );
  expect(
    nativeDelta(generation, messages, { ...frame, data: { ...data, messageId: 'other' } }),
  ).toBe(messages);
  expect(
    nativeDelta(generation, messages, { ...frame, data: { ...data, conversationId: 'other' } }),
  ).toBe(messages);
  expect(
    nativeDelta(generation, messages, {
      ...frame,
      data: { ...data, filepath: 'https://example.com/file' },
    }),
  ).toBe(messages);
  expect(nativeDelta(generation, messages, { event: 'attachment', data: { type: 'memory' } })).toBe(
    messages,
  );
});

test('native tool lifecycle preserves ordering and separates reused provider IDs', () => {
  let messages = nativeMessages(generation, [user]);
  const tool = (stepId: string, settled: boolean, overrides = {}) => ({
    event: 'on_native_tool_lifecycle',
    data: {
      conversationId: 'chat',
      responseMessageId: 'response',
      stepId,
      toolCallId: 'same',
      name: 'task',
      settled,
      ...overrides,
    },
  });
  for (const event of [
    delta('response', 'text', 'first'),
    tool('native:1:0', true),
    tool('native:1:0', false),
    tool('native:1:0', false),
    tool('native:1:0', true, { name: 'other' }),
    tool('native:1:0', true, { responseMessageId: 'other' }),
    delta('response', 'text', 'second'),
    tool('native:1:0', true),
    tool('native:2:0', false),
    tool('native:2:0', true, { failed: 'yes' }),
    tool('native:2:0', true, { failed: true }),
    tool('native:2:0', true, { failed: false }),
  ]) {
    messages = nativeDelta(generation, messages, event);
  }
  expect(messages[1].content).toEqual([
    { type: 'text', text: 'first', phase: 'final_answer' },
    {
      type: 'tool_call',
      tool_call: {
        type: 'function',
        id: 'same',
        nativeStepId: 'native:1:0',
        function: { name: 'task', arguments: '', output: null },
        progress: 1,
      },
    },
    { type: 'text', text: 'second', phase: 'final_answer' },
    {
      type: 'tool_call',
      tool_call: {
        type: 'function',
        id: 'same',
        nativeStepId: 'native:2:0',
        function: { name: 'task', arguments: '', output: null },
        progress: 1,
        runStepStatus: 'failed',
      },
    },
  ]);
});

test('manual compaction preserves the existing assistant anchor and sibling history on replay', () => {
  const anchor = {
    ...user,
    messageId: 'anchor',
    parentMessageId: 'user',
    isCreatedByUser: false,
    text: 'Prior answer',
    sender: 'Assistant',
  };
  const sibling = { ...anchor, messageId: 'sibling' };
  const compact = { ...generation, manualCompaction: true as const, userMessageId: 'anchor' };
  const live = nativeMessages(compact, [user, anchor, sibling]);
  expect(live.slice(0, 3)).toEqual([user, anchor, sibling]);
  expect(live[3]).toMatchObject({
    parentMessageId: 'anchor',
    isCreatedByUser: false,
    messageId: 'response',
  });
  expect(nativeMessages(compact, live)).toEqual(live);
  expect(() => nativeMessages(compact, [user, sibling])).toThrow('anchor');
});
