import { useQuery } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';
import { useAuthContext } from '~/hooks';

export type MCPServer = {
  name: string;
  enabled: boolean;
  plane?: string;
  transport?: string;
  tool_count?: number;
};

type MCPServersResponse = { enabled?: boolean; servers: MCPServer[] };

export const externalMcpServersQueryKey = ['native', 'mcp-servers'];

export function useLsmExternalMcpServers() {
  const owner = useAuthContext().user?.id ?? '';
  return useQuery<MCPServersResponse>({
    queryKey: [...externalMcpServersQueryKey, owner],
    queryFn: () =>
      request.get(`/api/ui/chat/settings/mcp-servers?owner=${encodeURIComponent(owner)}`),
    enabled: !!owner,
    retry: false,
    staleTime: 30_000,
    refetchOnMount: 'always',
  });
}
