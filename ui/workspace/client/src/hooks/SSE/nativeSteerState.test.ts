import type { NativeGeneration, TPendingSteer } from 'librechat-data-provider';
import type { PendingSteer } from '~/store/families';
import { reconcileNativeSteers, nativeAppliedSteerIds } from './nativeSteerState';

const gen: NativeGeneration = {
  runId: 'run',
  streamId: 'run',
  conversationId: 'chat',
  userMessageId: 'user',
  responseMessageId: 'response',
  generationCreatedAt: 123,
  generationProtocolVersion: 2,
  status: 'running',
};
const local: PendingSteer = {
  steerId: 'client',
  clientSteerId: 'client',
  text: 'next',
  status: 'sending',
  createdAt: 10,
  generationCreatedAt: 123,
  manualSkills: ['keep'],
};
const receipt: TPendingSteer = {
  steerId: 'server',
  clientSteerId: 'client',
  text: 'next',
  createdAt: 10,
};

test('matches an optimistic receipt and preserves local restoration context', () => {
  expect(reconcileNativeSteers(gen, [local], [receipt], [])).toEqual([
    expect.objectContaining({
      steerId: 'server',
      clientSteerId: 'client',
      status: 'pending',
      manualSkills: ['keep'],
      generationCreatedAt: 123,
    }),
  ]);
  expect(reconcileNativeSteers(gen, [local], [], [])).toEqual([local]);
});

test('a late pending snapshot cannot resurrect an applied steer', () => {
  expect(reconcileNativeSteers(gen, [local], [receipt], ['client'])).toEqual([]);
  const frame = {
    event: 'on_steer_applied',
    data: {
      conversationId: 'chat',
      responseMessageId: 'response',
      steerId: 'server',
      clientSteerId: 'client',
    },
  };
  expect(nativeAppliedSteerIds(gen, frame)).toEqual(['server', 'client']);
  expect(
    nativeAppliedSteerIds(gen, { ...frame, data: { ...frame.data, responseMessageId: 'other' } }),
  ).toEqual([]);
});

test('terminal leftovers remain manually recoverable and uncertain submissions are not discarded', () => {
  expect(reconcileNativeSteers(gen, [local], [receipt], [], true)).toEqual([
    expect.objectContaining({ steerId: 'server', status: 'failed', deliveryUncertain: false }),
  ]);
  expect(reconcileNativeSteers(gen, [local], [], [], true)).toEqual([
    expect.objectContaining({ status: 'failed', deliveryUncertain: true }),
  ]);
});
