import { useEffect, useRef } from 'react';
import { useStore } from 'jotai';
import { useNavigate } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useRecoilCallback, useSetRecoilState } from 'recoil';
import { useToastContext } from '@librechat/client';
import {
  Constants,
  QueryKeys,
  dataService,
  getNativePendingAction,
  getNativePendingSteers,
  getNativeSteeringRecovery,
  NativeGenerationError,
} from 'librechat-data-provider';
import type {
  Agents,
  NativeGeneration,
  TMessage,
  TPendingSteer,
  TSubmission,
} from 'librechat-data-provider';
import type { EventHandlerParams } from './useEventHandlers';
import type { QueuedMessageOrigin, RunEnd } from '~/store/families';
import { getSessionPrincipal } from '~/utils/session';
import { subscribeNativeRun } from './nativeSubscription';
import { nativeContextUsage } from './nativeContextUsage';
import { contextSnapshotFamily } from '~/store/usage';
import {
  reconcileNativeSteers,
  nativeAppliedSteerIds,
  reconcileNativeRecoveredSteers,
} from './nativeSteerState';
import { useAuthContext } from '~/hooks/AuthContext';
import useLocalize from '~/hooks/useLocalize';
import store from '~/store';
import { workspaceRoutePath } from '~/components/LSM/nativeControl';
import { pendingApprovalActionFamily } from '~/components/Chat/approval/state';
import { applyPendingAction } from '~/utils/approval';

type ChatHelpers = Pick<EventHandlerParams, 'setMessages' | 'setIsSubmitting' | 'setConversation'>;

const isSaved = (id?: string | null): id is string =>
  !!id &&
  ![Constants.NEW_CONVO, Constants.PENDING_CONVO, Constants.SEARCH].includes(id as Constants);

export default function useNativeSSE(
  submission: TSubmission | null,
  routeId: string | undefined,
  helpers: ChatHelpers,
  index: number,
  historyReady: boolean,
) {
  const { isAuthenticated } = useAuthContext();
  const queryClient = useQueryClient();
  const jotaiStore = useStore();
  const navigate = useNavigate();
  const { showToast } = useToastContext();
  const localize = useLocalize();
  const setSubmission = useSetRecoilState(store.submissionByIndex(index));
  const setShowStop = useSetRecoilState(store.showStopButtonByIndex(index));
  const setActiveRun = useSetRecoilState(store.activeRunFamily(index));
  const setRunEnd = useSetRecoilState(store.runEndByIndex(index));
  const restoreQueuedAdmission = useRecoilCallback(
    ({ set }) =>
      (cid: string, origin: QueuedMessageOrigin, rejected: boolean) => {
        const item = {
          ...origin.item,
          server: rejected
            ? { status: 'rejected' as const }
            : { status: 'uncertain' as const, reconciliationExpired: true },
          ...(rejected && { expectedPredecessorCreatedAt: undefined, clientRequestId: undefined }),
        };
        set(store.queuedMessagesByConvoId(cid), (previous) =>
          previous.some((row) => row.id === item.id) ? previous : [item, ...previous],
        );
      },
    [],
  );
  const clearRestoredAdmission = useRecoilCallback(
    ({ set }) =>
      (cid: string, id: string) => {
        set(store.queuedMessagesByConvoId(cid), (previous) =>
          previous.filter((row) => row.id !== id),
        );
      },
    [],
  );
  const setEpoch = useRecoilCallback(
    ({ set }) =>
      (generation: NativeGeneration, active: boolean) => {
        set(
          store.activeGenerationCreatedAtByConvoId(generation.conversationId),
          active ? generation.generationCreatedAt : null,
        );
        set(
          store.activeGenerationProtocolVersionByConvoId(generation.conversationId),
          generation.generationProtocolVersion,
        );
      },
    [],
  );
  const reconcileSteers = useRecoilCallback(
    ({ snapshot, set }) =>
      (
        generation: NativeGeneration,
        receipts: TPendingSteer[],
        applied: string[],
        terminal: boolean = false,
      ) => {
        const cid = generation.conversationId;
        const appliedAtom = store.appliedSteerIdsByConvoId(cid);
        const settled = [...new Set([...snapshot.getLoadable(appliedAtom).getValue(), ...applied])];
        set(appliedAtom, settled);
        set(store.acceptedSteerClientIdsByConvoId(cid), (previous) => [
          ...new Set([
            ...previous,
            ...receipts.flatMap((receipt) =>
              receipt.clientSteerId ? [receipt.clientSteerId] : [],
            ),
            ...applied,
          ]),
        ]);
        set(store.pendingSteersByConvoId(cid), (previous) =>
          reconcileNativeSteers(generation, previous, receipts, settled, terminal),
        );
      },
    [],
  );
  const settleSteers = useRecoilCallback(
    ({ set }) =>
      (conversationId: string, ids: string[]) => {
        set(store.appliedSteerIdsByConvoId(conversationId), (previous) => [
          ...new Set([...previous, ...ids]),
        ]);
        set(store.acceptedSteerClientIdsByConvoId(conversationId), (previous) => [
          ...new Set([...previous, ...ids]),
        ]);
        set(store.pendingSteersByConvoId(conversationId), (previous) =>
          previous.filter(
            (chip) =>
              !ids.includes(chip.steerId) &&
              (!chip.clientSteerId || !ids.includes(chip.clientSteerId)),
          ),
        );
      },
    [],
  );
  const latest = useRef({ helpers, navigate, showToast, localize });
  latest.current = { helpers, navigate, showToast, localize };
  const settled = useRef<string | null>(null);
  const submissionMatchesRoute =
    submission?.conversation != null &&
    (isSaved(routeId)
      ? submission.conversation.conversationId === routeId
      : !isSaved(submission.conversation.conversationId));
  const discovery = useQuery(
    ['streamStatus', routeId],
    () => dataService.getConversationGeneration(routeId!),
    {
      enabled: isAuthenticated && submission == null && isSaved(routeId) && historyReady,
      retry: false,
      refetchOnMount: 'always',
      refetchOnWindowFocus: false,
      refetchInterval: (data) => (data?.active ? false : 5000),
    },
  );
  const resumeRun = !submission && discovery.data?.active ? discovery.data.streamId : undefined;

  const recovery = useQuery(
    ['nativeSteeringRecovery', routeId],
    ({ signal }) => getNativeSteeringRecovery(routeId!, signal),
    {
      enabled: isAuthenticated && submission == null && isSaved(routeId) && historyReady,
      retry: false,
      refetchOnMount: 'always',
      refetchOnWindowFocus: true,
      refetchInterval: 5000,
    },
  );
  const applyRecovery = useRecoilCallback(
    ({ snapshot, set }) =>
      (cid: string, receipts: NonNullable<typeof recovery.data>['leftoverSteers']) => {
        const settledIds = snapshot.getLoadable(store.appliedSteerIdsByConvoId(cid)).getValue();
        set(store.pendingSteersByConvoId(cid), (previous) =>
          reconcileNativeRecoveredSteers(previous, receipts, settledIds),
        );
      },
    [],
  );
  useEffect(() => {
    if (
      !isAuthenticated ||
      submission != null ||
      !isSaved(routeId) ||
      !historyReady ||
      !recovery.data
    )
      return;
    applyRecovery(routeId, recovery.data.leftoverSteers);
  }, [isAuthenticated, submission, routeId, historyReady, recovery.data, applyRecovery]);

  useEffect(() => {
    if (
      !isAuthenticated ||
      (!submissionMatchesRoute && (!resumeRun || !isSaved(routeId))) ||
      (!submissionMatchesRoute && settled.current === resumeRun)
    )
      return;
    const controller = new AbortController();
    const signal = controller.signal;
    const source =
      submissionMatchesRoute && submission
        ? { submission }
        : { runId: resumeRun!, conversationId: routeId! };
    let generation: NativeGeneration | undefined;
    const owner = getSessionPrincipal();
    const queuedOrigin = submissionMatchesRoute
      ? (submission?.queuedMessageOrigin as QueuedMessageOrigin | undefined)
      : undefined;
    const queuedCid = submission?.conversation?.conversationId;
    let restored = false;
    const preserveQueued = (rejected: boolean) => {
      if (
        restored ||
        generation ||
        !owner ||
        getSessionPrincipal() !== owner ||
        !queuedOrigin ||
        !isSaved(queuedCid)
      )
        return;
      restored = true;
      restoreQueuedAdmission(queuedCid, queuedOrigin, rejected);
    };
    let rawMessages: TMessage[] = [];
    let actionPoll: ReturnType<typeof setInterval> | undefined;
    let actionReadInFlight = false;
    let finalSeen = false;
    let outcome: RunEnd['outcome'] | undefined;
    let steerReadRevision = 0;
    let steerReadInFlight = false;
    const appliedSteers = new Set<string>();
    let steeringTimer: ReturnType<typeof setInterval> | undefined;
    const stopSteering = () => {
      if (steeringTimer != null) clearInterval(steeringTimer);
      steeringTimer = undefined;
    };
    const refreshSteers = async () => {
      if (!generation || finalSeen || signal.aborted || steerReadInFlight) return;
      steerReadInFlight = true;
      const revision = steerReadRevision;
      try {
        const result = await getNativePendingSteers(generation.runId, signal);
        if (!signal.aborted && !finalSeen && revision === steerReadRevision) {
          reconcileSteers(generation, result.pendingSteers, [...appliedSteers]);
        }
      } catch (error) {
        if (
          error instanceof NativeGenerationError &&
          [401, 403, 404].includes(error.response.status)
        )
          stopSteering();
      } finally {
        steerReadInFlight = false;
        if (!signal.aborted && !finalSeen && revision !== steerReadRevision) void refreshSteers();
      }
    };

    const actionKeys = () =>
      generation
        ? [
            ...new Set([
              generation.conversationId,
              ...(routeId === Constants.NEW_CONVO ? [String(Constants.NEW_CONVO)] : []),
            ]),
          ]
        : [];
    const setPending = (pending: Agents.PendingAction | null) => {
      for (const key of actionKeys()) {
        const atom = pendingApprovalActionFamily(key);
        const previous = jotaiStore.get(atom);
        if (pending || previous?.runId === generation?.runId) jotaiStore.set(atom, pending);
      }
    };
    const stopActionPoll = () => {
      if (actionPoll != null) clearInterval(actionPoll);
      actionPoll = undefined;
    };

    const writeMessages = (messages: TMessage[]) => {
      if (signal.aborted || !generation) return;
      rawMessages = messages;
      const pending = jotaiStore.get(pendingApprovalActionFamily(generation.conversationId));
      const projected =
        pending?.runId === generation.runId && !finalSeen
          ? messages.map((message) =>
              message.messageId === generation?.responseMessageId
                ? applyPendingAction(message, pending)
                : message,
            )
          : messages;
      queryClient.setQueryData([QueryKeys.messages, generation.conversationId], projected);
      latest.current.helpers.setMessages(projected);
    };
    const refreshAction = async () => {
      if (!generation || signal.aborted || finalSeen || actionReadInFlight) return;
      actionReadInFlight = true;
      try {
        const { pendingAction } = await getNativePendingAction(generation.runId, signal);
        if (signal.aborted || finalSeen) return;
        const pending =
          pendingAction?.runId === generation.runId &&
          pendingAction.conversationId === generation.conversationId &&
          pendingAction.responseMessageId === generation.responseMessageId
            ? pendingAction
            : null;
        setPending(pending);
        writeMessages(rawMessages);
        if (!pending) stopActionPoll();
      } catch (error) {
        if (!signal.aborted && !finalSeen) {
          // No live authorization proof means no actionable controls.
          setPending(null);
          writeMessages(rawMessages);
          if (
            error instanceof NativeGenerationError &&
            [401, 403, 404].includes(error.response.status)
          )
            stopActionPoll();
        }
      } finally {
        actionReadInFlight = false;
      }
    };
    const observeAction = () => {
      if (actionPoll == null) actionPoll = setInterval(() => void refreshAction(), 2000);
      void refreshAction();
    };
    const invalidate = () => {
      void queryClient.invalidateQueries([QueryKeys.activeJobs]);
      void queryClient.invalidateQueries([QueryKeys.allConversations]);
      if (generation) {
        void queryClient.invalidateQueries(['nativeSteeringRecovery', generation.conversationId]);
        void queryClient.invalidateQueries(['streamStatus', generation.conversationId]);
        void queryClient.invalidateQueries([QueryKeys.conversation, generation.conversationId]);
      }
    };
    latest.current.helpers.setIsSubmitting(true);
    setShowStop(false);

    void (async () => {
      let completed = false;
      try {
        const result = await subscribeNativeRun(source, signal, {
          onAdmitted: (admitted, messages) => {
            if (signal.aborted) return;
            generation = admitted;
            if (owner && getSessionPrincipal() === owner && queuedOrigin && isSaved(queuedCid))
              clearRestoredAdmission(queuedCid, queuedOrigin.item.id);
            if (admitted.status === 'complete') outcome = 'completed';
            else if (admitted.status === 'aborted') outcome = 'aborted';
            else if (admitted.status === 'error' || admitted.status === 'interrupted')
              outcome = 'error';
            // Do not display a previous turn's snapshot as live usage.
            jotaiStore.set(contextSnapshotFamily(admitted.conversationId), null);
            writeMessages(messages);
            const active = admitted.status === 'running' || admitted.status === 'requires_action';
            setActiveRun(active ? admitted.runId : null);
            setEpoch(admitted, active);
            setShowStop(active);
            if (active) {
              steeringTimer = setInterval(() => void refreshSteers(), 2500);
              void refreshSteers();
            }
            if (admitted.status === 'requires_action') observeAction();
            latest.current.helpers.setConversation?.((previous) =>
              previous ? { ...previous, conversationId: admitted.conversationId } : previous,
            );
            if (
              routeId === Constants.NEW_CONVO &&
              window.location.pathname === workspaceRoutePath('c/new')
            ) {
              window.history.replaceState(
                window.history.state,
                '',
                workspaceRoutePath('c/' + encodeURIComponent(admitted.conversationId)) +
                  window.location.search,
              );
            }
            invalidate();
          },
          onMessages: writeMessages,
          onEvent: (frame) => {
            if (signal.aborted || finalSeen) return;
            if (generation) {
              const snapshot = nativeContextUsage(generation, frame);
              if (snapshot)
                jotaiStore.set(contextSnapshotFamily(generation.conversationId), snapshot);
            }
            if (frame.final === true) {
              finalSeen = true;
              outcome =
                frame.aborted === true ? 'aborted' : frame.error != null ? 'error' : 'completed';
              stopActionPoll();
              stopSteering();
              if (generation)
                reconcileSteers(
                  generation,
                  Array.isArray(frame.pendingSteers)
                    ? (frame.pendingSteers as TPendingSteer[])
                    : [],
                  [...appliedSteers],
                  true,
                );

              setPending(null);
              writeMessages(rawMessages);
            } else if (frame.event === 'on_pending_action') {
              // Historical journal actions are never directly actionable.
              observeAction();
            } else if (
              generation &&
              (frame.event === 'on_steer_updated' || frame.event === 'on_steer_applied')
            ) {
              const ids = nativeAppliedSteerIds(generation, frame);
              for (const id of ids) appliedSteers.add(id);
              if (ids.length) settleSteers(generation.conversationId, ids);
              steerReadRevision += 1;
              void refreshSteers();
            }
          },
        });
        if (signal.aborted || !result) return;
        completed = true;
        settled.current = result.runId;
        if (outcome && generation) {
          const parent = rawMessages.some(
            (message) => message.messageId === result.responseMessageId,
          )
            ? result.responseMessageId
            : result.userMessageId;
          setRunEnd({
            conversationId: result.conversationId,
            outcome,
            startedAsNewConvo: routeId === Constants.NEW_CONVO,
            endedAt: Date.now(),
            generationCreatedAt: result.generationCreatedAt,
            responseMessageId: parent,
          });
        }
      } catch (error) {
        if (signal.aborted) return;
        const status = error instanceof NativeGenerationError ? error.response.status : undefined;
        preserveQueued(
          status != null && status >= 400 && status < 500 && ![408, 425, 429].includes(status),
        );
        console.error('Native generation subscription failed', error);
        latest.current.showToast({
          message: latest.current.localize('com_ui_error_connection'),
          status: 'error',
        });
        if (!generation && submissionMatchesRoute && submission) {
          latest.current.helpers.setMessages(submission.messages);
        }
        if (generation) {
          // A broken read is not an abort. Keep the durable run discoverable,
          // and refresh authoritative history without inventing a final event.
          void queryClient.invalidateQueries([QueryKeys.messages, generation.conversationId]);
          settled.current = generation.runId;
        }
      } finally {
        if (!signal.aborted) {
          stopActionPoll();
          stopSteering();
          setPending(null);
          if (generation) setEpoch(generation, false);
          setActiveRun(null);
          setShowStop(false);
          latest.current.helpers.setIsSubmitting(false);
          if (submissionMatchesRoute)
            setSubmission((current) => (current === submission ? null : current));
          invalidate();
          if (
            generation &&
            routeId === Constants.NEW_CONVO &&
            window.location.pathname ===
              workspaceRoutePath('c/' + encodeURIComponent(generation.conversationId))
          ) {
            latest.current.navigate('/c/' + encodeURIComponent(generation.conversationId), {
              replace: true,
            });
          }
          // A terminal result has a persisted history; a transport error only
          // invalidates it. A later navigation may explicitly replay the run.
          if (completed && generation) {
            void queryClient.invalidateQueries([QueryKeys.messages, generation.conversationId]);
          }
        }
      }
    })();
    return () => {
      preserveQueued(false);
      controller.abort();
      stopActionPoll();
      stopSteering();
      setPending(null);
      if (generation) setEpoch(generation, false);
      setActiveRun(null);
      setShowStop(false);
      latest.current.helpers.setIsSubmitting(false);
    };
  }, [
    isAuthenticated,
    routeId,
    submission,
    submissionMatchesRoute,
    resumeRun,
    queryClient,
    jotaiStore,
    setEpoch,
    reconcileSteers,
    settleSteers,
    setActiveRun,
    setShowStop,
    setSubmission,
    setRunEnd,
    restoreQueuedAdmission,
    clearRestoredAdmission,
  ]);
}
