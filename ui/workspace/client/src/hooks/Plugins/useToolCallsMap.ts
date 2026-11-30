import { Constants, PermissionTypes, Permissions, ToolCallResult } from 'librechat-data-provider';
import { useMemo } from 'react';
import { useGetToolCalls } from '~/data-provider';
import useHasAccess from '~/hooks/Roles/useHasAccess';
import { mapToolCalls, logger } from '~/utils';

type ToolCallsMap = {
  [x: string]: ToolCallResult[] | undefined;
};

export default function useToolCallsMap({
  conversationId,
}: {
  conversationId: string;
}): ToolCallsMap | undefined {
  const canRunCode = useHasAccess({
    permissionType: PermissionTypes.RUN_CODE,
    permission: Permissions.USE,
  });
  const { data: toolCallsMap = null } = useGetToolCalls(
    { conversationId },
    {
      enabled:
        canRunCode &&
        conversationId.length > 0 &&
        conversationId !== Constants.NEW_CONVO &&
        conversationId !== Constants.PENDING_CONVO &&
        conversationId !== Constants.SEARCH,
      select: (res) => mapToolCalls(res),
    },
  );

  const result = useMemo<ToolCallsMap | undefined>(() => {
    return canRunCode && toolCallsMap !== null ? toolCallsMap : undefined;
  }, [canRunCode, toolCallsMap]);

  logger.log('tools', 'tool calls map:', result);
  return result;
}
