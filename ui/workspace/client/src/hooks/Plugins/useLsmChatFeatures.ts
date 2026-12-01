import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';

export type Features = {
  web: boolean;
  mcp?: boolean;
  mcpServers?: string[] | null;
  memory?: boolean;
};

type FeaturePatch = Partial<Features>;

/** Native conversation policy persists web research and external Control HTTP MCP preferences. */
export default function useLsmChatFeatures(conversationId?: string | null) {
  const client = useQueryClient();
  const hasChat = !!conversationId && !['new', 'new_conversation'].includes(conversationId);
  const url = hasChat
    ? `/api/ui/chat/conversations/${encodeURIComponent(conversationId!)}/features`
    : '/api/ui/chat/settings/features';
  const queryKey = ['workgate', 'chat-features', hasChat ? conversationId! : 'global'];
  const features = useQuery<Features>({ queryKey, queryFn: () => request.get(url), retry: false });
  const mutation = useMutation<
    Features,
    Error,
    { url: string; queryKey: string[]; patch: FeaturePatch }
  >({
    mutationFn: ({ url, patch }) => request.put(url, patch),
    onSuccess: (data, { queryKey }) => {
      client.setQueryData<Features>(queryKey, data);
      void client.invalidateQueries(queryKey);
      if (queryKey[2] === 'global') {
        void client.invalidateQueries(['workgate', 'chat-features']);
      }
    },
  });
  const canEdit = !!features.data && !features.isFetching && !mutation.isLoading;
  const toggle = (name: 'web' | 'mcp' | 'memory', value: boolean) => {
    if (canEdit) mutation.mutate({ url, queryKey, patch: { [name]: value } });
  };
  const setMcpServers = (mcpServers: string[] | null) => {
    if (canEdit) mutation.mutate({ url, queryKey, patch: { mcpServers } });
  };
  return {
    current: features.data,
    canEdit,
    toggle,
    setMcpServers,
    isError: features.isError || mutation.isError,
  };
}
