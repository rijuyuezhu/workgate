import {
  dataService,
  followNativeGeneration,
  getNativeGeneration,
  nativeTurnFromSubmission,
  startNativeGeneration,
} from 'librechat-data-provider';
import type { NativeGeneration, TMessage, TSubmission } from 'librechat-data-provider';
import { nativeMessages, nativeDelta } from './nativeMessage';

export type NativeSubscriptionCallbacks = {
  onAdmitted: (generation: NativeGeneration, messages: TMessage[]) => void;
  onMessages: (messages: TMessage[]) => void;
  onEvent?: (frame: Record<string, unknown>, generation: NativeGeneration) => void;
};

/** One generation subscription owns a single exact run and cursor. A fresh
 * mount replays from zero; a reconnect continues from the delivered cursor. */
export async function subscribeNativeRun(
  source: { submission: TSubmission } | { runId: string; conversationId: string },
  signal: AbortSignal,
  callbacks: NativeSubscriptionCallbacks,
): Promise<NativeGeneration | undefined> {
  let generation: NativeGeneration;
  if ('submission' in source) {
    const turn = nativeTurnFromSubmission(source.submission);
    try {
      generation = await startNativeGeneration(turn, signal);
    } catch (error) {
      // An ambiguous network failure may have committed the admission. Retry
      // only the same stable request ID, never generate a second one.
      if (!(error instanceof TypeError) || signal.aborted) throw error;
      generation = await startNativeGeneration(turn, signal);
    }
    if (
      !!turn.compact !== !!generation.manualCompaction ||
      (turn.compact ? turn.parentMessageId : turn.messageId) !== generation.userMessageId
    )
      throw new Error('Native admission identity mismatch');
    if (
      turn.conversationId &&
      !['new', 'new_conversation', 'pending'].includes(turn.conversationId) &&
      turn.conversationId !== generation.conversationId
    )
      throw new Error('Native conversation identity mismatch');
  } else {
    generation = await getNativeGeneration(source.runId, signal);
    if (generation.runId !== source.runId || generation.conversationId !== source.conversationId)
      throw new Error('Native attachment identity mismatch');
  }
  if (signal.aborted) return;
  const history = await dataService.getMessagesByConvoId(generation.conversationId);
  if (signal.aborted) return;

  if (!['running', 'requires_action'].includes(generation.status)) {
    // A deduplicated start or a race with a terminal generation must use the
    // persisted history, not replay a stale optimistic response.
    callbacks.onAdmitted(generation, history);
    return generation;
  }
  let messages = nativeMessages(generation, history);
  callbacks.onAdmitted(generation, messages);

  for await (const event of followNativeGeneration(generation.runId, signal)) {
    if (signal.aborted) return;
    if (event.data.final === true) {
      // The journal final commits together with message persistence. Fetch
      // authoritative history rather than trusting optimistic content.
      const settled = await dataService.getMessagesByConvoId(generation.conversationId);
      if (signal.aborted) return;
      callbacks.onEvent?.(event.data, generation);
      callbacks.onMessages(settled);
      return generation;
    }
    const next = nativeDelta(generation, messages, event.data);
    if (next !== messages) {
      messages = next;
      callbacks.onMessages(messages);
    }
    callbacks.onEvent?.(event.data, generation);
  }
  return undefined;
}
