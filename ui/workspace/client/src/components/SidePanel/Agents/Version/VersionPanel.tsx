import { useCallback, useMemo } from 'react';
import { ChevronLeft } from 'lucide-react';
import { Button, useToastContext } from '@librechat/client';
import type { AgentWithVersions, VersionContext, VersionRecord } from './types';
import {
  useGetAgentVersionsQuery,
  useRevertAgentVersionMutation,
  useGetExpandedAgentByIdQuery,
} from '~/data-provider';
import { useAgentPanelContext } from '~/Providers';
import VersionContent from './VersionContent';
import { useLocalize } from '~/hooks';
import { Panel } from '~/common';

export default function VersionPanel() {
  const localize = useLocalize();
  const { showToast } = useToastContext();
  const { agent_id, setActivePanel } = useAgentPanelContext();

  const selectedAgentId = agent_id ?? '';

  const { data: agent } = useGetExpandedAgentByIdQuery(selectedAgentId, {
    enabled: !!selectedAgentId,
  });
  const {
    data: versionsData,
    isLoading,
    error,
    refetch,
  } = useGetAgentVersionsQuery(selectedAgentId);

  const revertAgentVersion = useRevertAgentVersionMutation({
    onSuccess: () => {
      showToast({
        message: localize('com_ui_agent_version_restore_success'),
        status: 'success',
      });
      refetch();
    },
    onError: () => {
      showToast({
        message: localize('com_ui_agent_version_restore_error'),
        status: 'error',
      });
    },
  });

  const agentWithVersions = agent as AgentWithVersions | undefined;

  const currentAgent = useMemo(() => {
    if (!agentWithVersions) return null;
    return {
      name: agentWithVersions.name,
      description: agentWithVersions.description,
      instructions: agentWithVersions.instructions,
      artifacts: agentWithVersions.artifacts,
      capabilities: agentWithVersions.capabilities,
      tools: agentWithVersions.tools,
      edges: agentWithVersions.edges,
    };
  }, [agentWithVersions]);

  const versionRecords = useMemo<VersionRecord[]>(() => versionsData ?? [], [versionsData]);

  // The native repository returns exact revision numbers, newest first.
  const versions = useMemo(
    () =>
      [...versionRecords]
        .filter((record) => Number.isSafeInteger(record.version) && record.version > 0)
        .sort((a, b) => b.version - a.version),
    [versionRecords],
  );
  const activeVersion = useMemo(
    () => versions.find((record) => record.version === agentWithVersions?.version) ?? null,
    [versions, agentWithVersions?.version],
  );
  const versionIds = useMemo(
    () =>
      versions.map((version, id) => ({
        id,
        revision: version.version,
        version,
        isActive: version === activeVersion,
      })),
    [versions, activeVersion],
  );

  const versionContext: VersionContext = useMemo(
    () => ({
      versions,
      versionIds,
      currentAgent,
      selectedAgentId,
      activeVersion,
    }),
    [versions, versionIds, currentAgent, selectedAgentId, activeVersion],
  );

  const handleRestore = useCallback(
    (displayIndex: number) => {
      const versionWithId = versionIds.find((v) => v.id === displayIndex);

      if (versionWithId) {
        revertAgentVersion.mutate({
          agent_id: selectedAgentId,
          version: versionWithId.revision,
        });
      }
    },
    [revertAgentVersion, selectedAgentId, versionIds],
  );

  const versionCount = versionIds.length;
  const countLabel =
    versionCount > 0
      ? localize(
          versionCount === 1 ? 'com_ui_agent_version_count_one' : 'com_ui_agent_version_count',
          { count: versionCount },
        )
      : null;

  return (
    <div className="scrollbar-gutter-stable h-full min-h-[40vh] overflow-auto pb-12 text-sm">
      <header className="grid grid-cols-[auto_1fr_auto] items-center gap-2 px-2 pb-2 pt-1">
        <Button
          variant="subtle"
          size="icon"
          onClick={() => setActivePanel(Panel.builder)}
          aria-label={localize('com_ui_back_to_builder')}
          className="flex-shrink-0 text-text-secondary hover:text-text-primary"
        >
          <ChevronLeft className="h-5 w-5" strokeWidth={1.75} aria-hidden="true" />
        </Button>
        <div className="flex flex-col items-center">
          <h2 className="text-base font-semibold text-text-primary">
            {localize('com_ui_agent_version_history')}
          </h2>
          {countLabel && (
            <p className="text-xs text-text-secondary" aria-live="polite">
              {countLabel}
            </p>
          )}
        </div>
        <span aria-hidden="true" className="h-10 w-10" />
      </header>
      <div className="flex flex-col px-2 pt-2">
        <VersionContent
          selectedAgentId={selectedAgentId}
          isLoading={isLoading}
          error={error}
          versionContext={versionContext}
          onRestore={handleRestore}
        />
      </div>
    </div>
  );
}
