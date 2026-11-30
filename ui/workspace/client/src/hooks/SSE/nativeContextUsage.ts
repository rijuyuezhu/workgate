import type { NativeGeneration, TContextUsageEvent } from 'librechat-data-provider';
import type { ContextSnapshot } from '~/store/usage';

const isCount = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;

const requiredCounts = [
  'maxContextTokens',
  'instructionTokens',
  'systemMessageTokens',
  'dynamicInstructionTokens',
  'toolSchemaTokens',
  'summaryTokens',
  'toolCount',
  'messageCount',
  'messageTokens',
  'availableForMessages',
] as const;

/** Native snapshots describe a confirmed model call, not a speculative
 * tokenizer count. A missing context limit is represented by zero. */
export function nativeContextUsage(
  generation: NativeGeneration,
  frame: Record<string, unknown>,
): ContextSnapshot | null {
  if (frame.event !== 'on_context_usage' || !frame.data || typeof frame.data !== 'object')
    return null;
  const data = frame.data as Partial<TContextUsageEvent>;
  if (
    data.runId !== generation.runId ||
    !isCount(data.providerInputTokens) ||
    data.providerInputTokens === 0 ||
    !isCount(data.providerOutputTokens) ||
    !data.breakdown ||
    !requiredCounts.every((key) => isCount(data.breakdown?.[key]))
  )
    return null;

  return {
    ...data,
    breakdown: data.breakdown,
    anchorMessageId: generation.responseMessageId,
  };
}
