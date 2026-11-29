import { useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useRecoilCallback, useSetRecoilState } from 'recoil';
import { useToastContext } from '@librechat/client';
import { Constants, QueryKeys, dataService } from 'librechat-data-provider';
import type { NativeGeneration, TMessage, TSubmission } from 'librechat-data-provider';
import type { EventHandlerParams } from './useEventHandlers';
import { subscribeNativeRun } from './nativeSubscription';
import { useAuthContext } from '~/hooks/AuthContext';
import useLocalize from '~/hooks/useLocalize';
import store from '~/store';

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
  const navigate = useNavigate();
  const { showToast } = useToastContext();
  const localize = useLocalize();
  const setSubmission = useSetRecoilState(store.submissionByIndex(index));
  const setShowStop = useSetRecoilState(store.showStopButtonByIndex(index));
  const setActiveRun = useSetRecoilState(store.activeRunFamily(index));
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
  const latest = useRef({ helpers, navigate, showToast, localize });
  latest.current = { helpers, navigate, showToast, localize };
  const settled = useRef<string | null>(null);
  const submissionMatchesRoute =
    submission != null &&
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
    const writeMessages = (messages: TMessage[]) => {
      if (signal.aborted || !generation) return;
      queryClient.setQueryData([QueryKeys.messages, generation.conversationId], messages);
      latest.current.helpers.setMessages(messages);
    };
    const invalidate = () => {
      void queryClient.invalidateQueries([QueryKeys.activeJobs]);
      void queryClient.invalidateQueries([QueryKeys.allConversations]);
      if (generation) {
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
            writeMessages(messages);
            const active = admitted.status === 'running' || admitted.status === 'requires_action';
            setActiveRun(active ? admitted.runId : null);
            setEpoch(admitted, active);
            setShowStop(active);
            latest.current.helpers.setConversation?.((previous) =>
              previous ? { ...previous, conversationId: admitted.conversationId } : previous,
            );
            if (routeId === Constants.NEW_CONVO && window.location.pathname === '/c/new') {
              window.history.replaceState(
                window.history.state,
                '',
                '/c/' + encodeURIComponent(admitted.conversationId) + window.location.search,
              );
            }
            invalidate();
          },
          onMessages: writeMessages,
        });
        if (signal.aborted || !result) return;
        completed = true;
        settled.current = result.runId;
      } catch (error) {
        if (signal.aborted) return;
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
            window.location.pathname === '/c/' + encodeURIComponent(generation.conversationId)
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
      controller.abort();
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
    setEpoch,
    setActiveRun,
    setShowStop,
    setSubmission,
  ]);
}
