import type { TSubmission } from './types';
import type { Agents } from './types/agents';
import type { TPendingSteer } from './types/runs';
import { isAssistantsEndpoint } from './schemas';
import { workgateFetch } from './workgate-session';

const ROOT = '/api/ui/chat/generations';
const PROTOCOL_HEADER = 'X-LibreChat-Generation-Protocol';
const MAX_FRAME = 1024 * 1024;

export type NativeGeneration = {
  runId: string;
  streamId: string;
  conversationId: string;
  userMessageId: string;
  responseMessageId: string;
  generationCreatedAt: number;
  generationProtocolVersion: 1 | 2;
  status: 'running' | 'requires_action' | 'complete' | 'error' | 'aborted' | 'interrupted';
  resumed?: boolean;
  manualCompaction?: true;
};

export type NativeTurn = {
  text: string;
  compact?: true;
  clientRequestId: string;
  messageId?: string;
  conversationId?: string | null;
  parentMessageId?: string | null;
  expectedPredecessorCreatedAt?: number;
  projectId?: string | null;
  agent_id?: string | null;
  endpoint?: string;
  model?: string;
  files?: { file_id: string }[];
  manualSkills?: string[];
  lsmSampling?: { temperature?: number; top_p?: number; max_tokens?: number };
  taskMachine?: string;
  ephemeralAgent?: { ask_user_question: boolean };
};

/** Project an ordinary upstream submission onto the native admission contract.
 * Optimistic assistant IDs, conversation history, and execution grants are
 * never sent. Unsupported turn modes must not turn into ordinary messages. */
export function nativeTurnFromSubmission(submission: TSubmission): NativeTurn {
  const { conversation, endpointOption, userMessage, ephemeralAgent } = submission;
  const endpoint = endpointOption.endpoint ?? conversation.endpoint;
  if (
    submission.isEdited ||
    submission.isContinued ||
    (submission.isRegenerate && !submission.compact) ||
    submission.isTemporary ||
    submission.editedContent ||
    submission.recoverySteerId ||
    submission.addedConvo ||
    endpointOption.assistant_id ||
    isAssistantsEndpoint(endpoint) ||
    submission.codeEnvironmentMode === 'attached' ||
    submission.codeWorkspaces?.length
  ) {
    throw new Error('Unsupported native turn mode');
  }
  if (!submission.clientRequestId) throw new Error('A stable generation request id is required');
  if (submission.compact) {
    const cid = conversation.conversationId;
    const anchor = userMessage.parentMessageId;
    if (
      !cid ||
      ['new', 'new_conversation', 'pending', 'search'].includes(cid) ||
      !anchor ||
      anchor === '00000000-0000-0000-0000-000000000000' ||
      userMessage.text?.trim() ||
      userMessage.files?.length ||
      submission.manualSkills?.length ||
      submission.expectedPredecessorCreatedAt != null ||
      submission.queuedMessageOrigin
    ) {
      throw new Error('Unsupported native compact submission');
    }
    return {
      text: '',
      compact: true,
      clientRequestId: submission.clientRequestId,
      conversationId: cid,
      parentMessageId: anchor,
    };
  }
  if (!userMessage.text?.trim()) throw new Error('Native turn requires text');
  if (
    ephemeralAgent?.mcp?.length ||
    ephemeralAgent?.file_search ||
    ephemeralAgent?.execute_code ||
    ephemeralAgent?.artifacts ||
    ephemeralAgent?.run_in_background ||
    ephemeralAgent?.describe_intent
  ) {
    throw new Error('Unsupported native ephemeral tools');
  }
  const files = userMessage.files?.map(({ file_id }) => {
    if (!file_id) throw new Error('Native attachment requires a file ID');
    return { file_id };
  });
  const model = endpointOption.model ?? conversation.model;
  return {
    text: userMessage.text,
    clientRequestId: submission.clientRequestId,
    messageId: userMessage.messageId,
    conversationId: conversation.conversationId,
    parentMessageId: userMessage.parentMessageId,
    ...(submission.expectedPredecessorCreatedAt != null && {
      expectedPredecessorCreatedAt: submission.expectedPredecessorCreatedAt,
    }),
    projectId: conversation.chatProjectId,
    agent_id: endpointOption.agent_id ?? conversation.agent_id,
    ...(endpoint ? { endpoint } : {}),
    ...(model ? { model } : {}),
    ...(files?.length ? { files } : {}),
    ...(submission.manualSkills?.length ? { manualSkills: submission.manualSkills } : {}),
    ...(conversation.lsmSampling ? { lsmSampling: conversation.lsmSampling } : {}),
    ...(ephemeralAgent?.ask_user_question === true
      ? { ephemeralAgent: { ask_user_question: true } }
      : {}),
  };
}

export type NativeGenerationEvent = {
  id: string;
  data: Record<string, unknown>;
};

export class NativeGenerationError extends Error {
  readonly response: { status: number; data: unknown };
  constructor(status: number, data: unknown) {
    super('Native generation request failed (' + status + ')');
    this.response = { status, data };
  }
}

const runPath = (runId: string) => ROOT + '/' + encodeURIComponent(runId);

async function jsonRequest<T>(
  url: string,
  method: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await workgateFetch(url, {
    method,
    headers: {
      Accept: 'application/json',
      [PROTOCOL_HEADER]: '2',
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    signal,
  });
  const text = await response.text();
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    data = text;
  }
  if (!response.ok) throw new NativeGenerationError(response.status, data);
  return data as T;
}

export function getNativeChatCapabilities(
  owner: string,
  signal?: AbortSignal,
): Promise<{ compactionEnabled: boolean }> {
  return jsonRequest(
    '/api/ui/chat/capabilities?owner=' + encodeURIComponent(owner),
    'GET',
    undefined,
    signal,
  );
}

/** Admission is idempotent only with a stable request id; callers own retries. */
export function startNativeGeneration(
  turn: NativeTurn,
  signal?: AbortSignal,
): Promise<NativeGeneration> {
  if (!turn.clientRequestId) throw new Error('A stable generation request id is required');
  return jsonRequest(ROOT, 'POST', turn, signal);
}

export function getNativeGeneration(
  runId: string,
  signal?: AbortSignal,
): Promise<NativeGeneration> {
  return jsonRequest(runPath(runId), 'GET', undefined, signal);
}

export function attachNativeGeneration(
  runId: string,
  signal?: AbortSignal,
): Promise<NativeGeneration> {
  return jsonRequest(runPath(runId) + '/attach', 'POST', {}, signal);
}

export function abortNativeGeneration(
  runId: string,
  signal?: AbortSignal,
): Promise<NativeGeneration & { success: true }> {
  return jsonRequest(runPath(runId) + '/abort', 'POST', {}, signal);
}

export function getNativePendingAction(
  runId: string,
  signal?: AbortSignal,
): Promise<{ pendingAction: Agents.PendingAction | null }> {
  return jsonRequest(runPath(runId) + '/action', 'GET', undefined, signal);
}

export type NativeActionResolution =
  | { actionId: string; type: 'tool_approval'; resolutions: Agents.ToolApprovalResolution[] }
  | {
      actionId: string;
      type: 'ask_user_question';
      answer?: string;
      answers?: Record<string, string>;
    };

/** The action ID is a one-shot native claim, not a new model turn. */
export function resolveNativeAction(
  runId: string,
  resolution: NativeActionResolution,
  signal?: AbortSignal,
): Promise<NativeGeneration & { resolved: true }> {
  return jsonRequest(runPath(runId) + '/action', 'POST', resolution, signal);
}

export function getNativePendingSteers(
  runId: string,
  signal?: AbortSignal,
): Promise<{ pendingSteers: TPendingSteer[]; leftoverSteers?: TPendingSteer[] }> {
  return jsonRequest(runPath(runId) + '/steering', 'GET', undefined, signal);
}

export type NativeLeftoverSteer = TPendingSteer & {
  runId: string;
  generationCreatedAt: number;
  generationProtocolVersion: 1 | 2;
};

export function getNativeSteeringRecovery(
  conversationId: string,
  signal?: AbortSignal,
): Promise<{ leftoverSteers: NativeLeftoverSteer[] }> {
  return jsonRequest(
    ROOT + '/conversation/' + encodeURIComponent(conversationId) + '/steering-recovery',
    'GET',
    undefined,
    signal,
  );
}

/** Mutation target is a durable run, not the reusable conversation stream ID. */
export function mutateNativeSteering<T>(
  runId: string,
  operation: 'enqueue' | 'arm' | 'cancel',
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<T> {
  const path = runPath(runId) + '/steering' + (operation === 'enqueue' ? '' : '/' + operation);
  return jsonRequest(path, 'POST', body, signal);
}

// SQLite sequence IDs can exceed JavaScript's safe integer range. Preserve the
// decimal cursor exactly, including across reconnects, rather than coercing it.
function validCursor(value: string): boolean {
  return (
    /^(0|[1-9][0-9]{0,18})$/.test(value) && (value.length < 19 || value <= '9223372036854775807')
  );
}

function later(a: string, b: string): boolean {
  return a.length > b.length || (a.length === b.length && a > b);
}

/** Replay the durable native journal. EOF is not proof of completion: callers
 * must observe a final frame or reconcile through getNativeGeneration. */
export async function* nativeGenerationEvents(
  runId: string,
  after = '0',
  signal?: AbortSignal,
): AsyncGenerator<NativeGenerationEvent> {
  if (!validCursor(after)) throw new Error('Invalid native generation cursor');
  const url = runPath(runId) + '/events?after=' + encodeURIComponent(after);
  const response = await workgateFetch(url, {
    method: 'GET',
    headers: { Accept: 'text/event-stream', [PROTOCOL_HEADER]: '2' },
    signal,
  });
  if (!response.ok) throw new NativeGenerationError(response.status, await response.text());
  if (
    !response.body ||
    !response.headers.get('content-type')?.toLowerCase().startsWith('text/event-stream')
  ) {
    throw new Error('Invalid native generation event stream');
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let buffer = '';
  let id: string | undefined;
  let parts: string[] = [];
  let size = 0;
  let cursor = after;
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let end: number;
      while ((end = buffer.indexOf('\n')) !== -1) {
        const raw = buffer.slice(0, end);
        buffer = buffer.slice(end + 1);
        const line = raw.endsWith('\r') ? raw.slice(0, -1) : raw;
        if (line.length > MAX_FRAME) throw new Error('Native generation frame too large');
        if (!line) {
          if (parts.length > 0) {
            if (!id || !validCursor(id) || !later(id, cursor))
              throw new Error('Invalid native generation event id');
            const data: unknown = JSON.parse(parts.join('\n'));
            if (!data || typeof data !== 'object' || Array.isArray(data))
              throw new Error('Invalid native generation event');
            cursor = id;
            yield { id, data: data as Record<string, unknown> };
          }
          id = undefined;
          parts = [];
          size = 0;
          continue;
        }
        if (line.startsWith(':')) continue;
        const separator = line.indexOf(':');
        const field = separator < 0 ? line : line.slice(0, separator);
        let fieldValue = separator < 0 ? '' : line.slice(separator + 1);
        if (fieldValue.startsWith(' ')) fieldValue = fieldValue.slice(1);
        if (field === 'id') id = fieldValue;
        if (field === 'data') {
          size += fieldValue.length + 1;
          if (size > MAX_FRAME) throw new Error('Native generation frame too large');
          parts.push(fieldValue);
        }
      }
      if (buffer.length > MAX_FRAME) throw new Error('Native generation frame too large');
      if (done) {
        if (buffer || parts.length > 0 || id !== undefined)
          throw new Error('Truncated native generation event');
        return;
      }
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      /* connection already failed or closed */
    }
    reader.releaseLock();
  }
}

/** A dropped connection is not a completed generation. Resume at the last
 * delivered journal cursor without posting another turn or acquiring a grant. */
export async function* followNativeGeneration(
  runId: string,
  signal: AbortSignal,
  {
    after = '0',
    retryDelays = [250, 1000, 2500, 5000],
  }: {
    after?: string;
    retryDelays?: readonly number[];
  } = {},
): AsyncGenerator<NativeGenerationEvent> {
  if (!validCursor(after)) throw new Error('Invalid native generation cursor');
  let cursor = after;
  let failures = 0;
  while (!signal.aborted) {
    let retry = false;
    try {
      for await (const event of nativeGenerationEvents(runId, cursor, signal)) {
        if (signal.aborted) return;
        cursor = event.id;
        failures = 0;
        yield event;
        if (event.data.final === true) return;
      }
      retry = true;
    } catch (error) {
      if (signal.aborted) return;
      // Do not retry authorization, invalid protocol, or malformed journal
      // frames. A truncated frame can be replayed from the previous cursor.
      retry =
        error instanceof TypeError ||
        (error instanceof NativeGenerationError && error.response.status >= 500) ||
        (error instanceof Error && error.message === 'Truncated native generation event');
      if (!retry) throw error;
    }
    if (signal.aborted) return;
    if (!retry || failures >= retryDelays.length) {
      throw new Error('Native generation stream ended without a final event');
    }
    const delay = retryDelays[failures++];
    await new Promise<void>((resolve) => {
      const finish = () => {
        clearTimeout(timer);
        signal.removeEventListener('abort', finish);
        resolve();
      };
      const timer = setTimeout(finish, delay);
      signal.addEventListener('abort', finish, { once: true });
      if (signal.aborted) finish();
    });
  }
}
