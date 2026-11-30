import type { TSubmission } from '../src/types';
import { nativeTurnFromSubmission } from '../src/workgate-generation';

const submission = (overrides: Partial<TSubmission> = {}): TSubmission =>
  ({
    conversation: {
      conversationId: 'chat-1',
      chatProjectId: 'project-1',
      lsmSampling: { temperature: 0.3 },
    },
    endpointOption: { endpoint: 'Lab Channel', model: 'model-1', agent_id: 'agent-1' },
    userMessage: {
      messageId: 'user-1',
      parentMessageId: 'parent-1',
      text: 'Hello',
      responseMessageId: 'optimistic-assistant',
      files: [{ file_id: 'file-1', filepath: '/unsafe/local/path' }],
    },
    messages: [],
    isTemporary: false,
    clientRequestId: 'request-1',
    manualSkills: ['skill-1'],
    ephemeralAgent: { ask_user_question: true, web_search: true },
    ...overrides,
  }) as TSubmission;

test('projects only native admission fields and preserves request identity', () => {
  const turn = nativeTurnFromSubmission(submission());
  expect(turn).toEqual({
    text: 'Hello',
    clientRequestId: 'request-1',
    messageId: 'user-1',
    conversationId: 'chat-1',
    parentMessageId: 'parent-1',
    projectId: 'project-1',
    agent_id: 'agent-1',
    endpoint: 'Lab Channel',
    model: 'model-1',
    files: [{ file_id: 'file-1' }],
    manualSkills: ['skill-1'],
    lsmSampling: { temperature: 0.3 },
    ephemeralAgent: { ask_user_question: true },
  });
  expect(nativeTurnFromSubmission(submission())).toEqual(turn);
});

test.each([
  { isEdited: true },
  { isContinued: true },
  { isRegenerate: true },
  { compact: true },
  { isTemporary: true },
  { recoverySteerId: 'steer-1' },
  { codeEnvironmentMode: 'attached' as const },
  { ephemeralAgent: { execute_code: true } },
  { ephemeralAgent: { mcp: ['server'] } },
])('refuses unsupported turn semantics: %j', (overrides) => {
  expect(() => nativeTurnFromSubmission(submission(overrides))).toThrow('Unsupported native');
});

test('rejects missing request identity or missing attachment identity', () => {
  expect(() => nativeTurnFromSubmission(submission({ clientRequestId: undefined }))).toThrow(
    'stable generation request id',
  );
  const invalid = submission();
  invalid.userMessage.files = [{ filename: 'file' }];
  expect(() => nativeTurnFromSubmission(invalid)).toThrow('file ID');
});

test('projects a queued predecessor without transmitting client queue state', () => {
  const queued = nativeTurnFromSubmission(submission({ expectedPredecessorCreatedAt: 123 }));
  expect(queued.expectedPredecessorCreatedAt).toBe(123);
  expect(queued.parentMessageId).toBe('parent-1');
  expect(queued).not.toHaveProperty('queuedMessageOrigin');
});

test('projects manual compaction as an anchored summarize-only request', () => {
  const compact = submission({
    compact: true,
    isRegenerate: true,
    manualSkills: [],
    userMessage: {
      ...submission().userMessage,
      text: '',
      files: [],
      parentMessageId: 'existing-assistant',
    },
  });
  expect(nativeTurnFromSubmission(compact)).toEqual({
    text: '',
    compact: true,
    clientRequestId: 'request-1',
    conversationId: 'chat-1',
    parentMessageId: 'existing-assistant',
  });
  expect(() => nativeTurnFromSubmission({ ...compact, expectedPredecessorCreatedAt: 1 })).toThrow(
    'Unsupported native',
  );
});
