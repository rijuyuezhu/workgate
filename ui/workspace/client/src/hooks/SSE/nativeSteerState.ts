import type { NativeGeneration, NativeLeftoverSteer, TPendingSteer } from 'librechat-data-provider';
import type { PendingSteer } from '~/store/families';

const ids = (steer: { steerId: string; clientSteerId?: string }) => [
  steer.steerId,
  ...(steer.clientSteerId ? [steer.clientSteerId] : []),
];

/** Merge native queue receipts into the retained composer without erasing an
 * in-flight optimistic send or reintroducing an already-applied steer. */
export function reconcileNativeSteers(
  generation: NativeGeneration,
  previous: PendingSteer[],
  receipts: TPendingSteer[],
  applied: string[],
  terminal = false,
): PendingSteer[] {
  const appliedSet = new Set(applied);
  const seen = new Set<string>();
  const next: PendingSteer[] = [];
  for (const receipt of receipts) {
    if (ids(receipt).some((id) => appliedSet.has(id) || seen.has(id))) continue;
    ids(receipt).forEach((id) => seen.add(id));
    const local = previous.find((chip) => ids(chip).some((id) => ids(receipt).includes(id)));
    const keepPreempt = (local?.preemptRevision ?? 0) > (receipt.preemptRevision ?? 0);
    next.push({
      ...local,
      ...receipt,
      status: terminal ? 'failed' : 'pending',
      nativeRunId: generation.runId,
      nativeLeftover: terminal,
      nativeRecoveryVerified: false,
      deliveryUncertain: false,
      generationCreatedAt: generation.generationCreatedAt,
      generationProtocolVersion: generation.generationProtocolVersion,
      createdAt: receipt.createdAt ?? local?.createdAt ?? Date.now(),
      preempt: keepPreempt ? local?.preempt : receipt.preempt,
      preemptRevision: keepPreempt ? local?.preemptRevision : receipt.preemptRevision,
      files: receipt.files as PendingSteer['files'],
      quotes: receipt.quotes ?? local?.quotes,
    });
  }
  for (const chip of previous) {
    if (ids(chip).some((id) => seen.has(id) || appliedSet.has(id))) continue;
    if (
      chip.generationCreatedAt !== generation.generationCreatedAt ||
      chip.status === 'sending' ||
      chip.status === 'failed'
    ) {
      next.push(
        terminal &&
          chip.generationCreatedAt === generation.generationCreatedAt &&
          chip.status === 'sending'
          ? { ...chip, status: 'failed', deliveryUncertain: true }
          : chip,
      );
    }
  }
  return next;
}

/** Only a fresh recovery read makes a terminal receipt actionable. The list
 * is bounded server-side; absent receipts stay durable on the server until
 * their turn in the recovery window. Never overwrite unrelated local failures. */
export function reconcileNativeRecoveredSteers(
  previous: PendingSteer[],
  receipts: NativeLeftoverSteer[],
  settled: string[],
): PendingSteer[] {
  const seen = new Set(settled);
  const next: PendingSteer[] = [];
  for (const receipt of receipts) {
    if (ids(receipt).some((id) => seen.has(id))) continue;
    ids(receipt).forEach((id) => seen.add(id));
    const local = previous.find((chip) => ids(chip).some((id) => ids(receipt).includes(id)));
    next.push({
      ...local,
      ...receipt,
      files: receipt.files as PendingSteer['files'],
      createdAt: receipt.createdAt ?? local?.createdAt ?? Date.now(),
      status: 'failed',
      deliveryUncertain: false,
      nativeRunId: receipt.runId,
      nativeLeftover: true,
      nativeRecoveryVerified: true,
    });
  }
  return [
    ...next,
    ...previous.filter((chip) => !chip.nativeLeftover && !ids(chip).some((id) => seen.has(id))),
  ];
}

export function nativeAppliedSteerIds(
  generation: NativeGeneration,
  frame: Record<string, unknown>,
): string[] {
  if (frame.event !== 'on_steer_applied') return [];
  const data = frame.data as
    | {
        conversationId?: string;
        responseMessageId?: string;
        steerId?: string;
        clientSteerId?: string;
      }
    | undefined;
  if (
    !data ||
    data.conversationId !== generation.conversationId ||
    data.responseMessageId !== generation.responseMessageId ||
    typeof data.steerId !== 'string'
  )
    return [];
  return ids({
    steerId: data.steerId,
    clientSteerId: typeof data.clientSteerId === 'string' ? data.clientSteerId : undefined,
  });
}
