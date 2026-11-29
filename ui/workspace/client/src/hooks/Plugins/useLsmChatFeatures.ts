import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';

type Features = { web: boolean };

/** Native conversation policy exposes web research only. Owner memory and
 * Agent MCP configuration are distinct resources, not per-chat switches. */
export default function useLsmChatFeatures(conversationId?: string | null) {
  const client = useQueryClient();
  const hasChat = !!conversationId && !['new', 'new_conversation'].includes(conversationId);
  const url = hasChat
    ? `/api/ui/chat/conversations/${encodeURIComponent(conversationId!)}/features`
    : '/api/ui/chat/settings/features';
  const queryKey = ['workgate', 'chat-features', hasChat ? conversationId! : 'global'];
  const features = useQuery<Features>({ queryKey, queryFn: () => request.get(url), retry: false });
  const mutation = useMutation<Features, Error, { url: string; queryKey: string[]; web: boolean }>({
    mutationFn: ({ url, web }) => request.put(url, { web }),
    onSuccess: (data, { queryKey }) => {
      client.setQueryData<Features>(queryKey, data);
      void client.invalidateQueries(queryKey);
      if (queryKey[2] === 'global') {
        void client.invalidateQueries(['workgate', 'chat-features']);
      }
    },
  });
  const canEdit = !!features.data && !features.isFetching && !mutation.isLoading;
  const toggle = (_name: 'web', web: boolean) => {
    if (canEdit) mutation.mutate({ url, queryKey, web });
  };
  return {
    current: features.data,
    canEdit,
    toggle,
    isError: features.isError || mutation.isError,
  };
}
