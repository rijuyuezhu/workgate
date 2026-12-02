import { useFormContext, useWatch } from 'react-hook-form';
import type { AgentForm } from '~/common';
import { nativeControlUrl } from '~/components/LSM/nativeControl';
import { useLocalize } from '~/hooks';
import { useLsmExternalMcpServers, type MCPServer } from '~/hooks/Plugins/useLsmExternalMcpServers';

export { useLsmExternalMcpServers };

export function isExternalMcpSelected(server: MCPServer, selected: string[] | null | undefined) {
  return server.enabled && (selected == null || selected.includes(server.name));
}

export function useSelectedExternalMcpServers() {
  const { control } = useFormContext<AgentForm>();
  const selected = useWatch({ control, name: 'mcp_servers' });
  const { data } = useLsmExternalMcpServers();
  return (data?.servers ?? []).filter((server) => isExternalMcpSelected(server, selected));
}

/** Agent selection is a ceiling, not a server registration or an execution grant. */
export default function LsmExternalMcpServers() {
  const localize = useLocalize();
  const { control, setValue } = useFormContext<AgentForm>();
  const selected = useWatch({ control, name: 'mcp_servers' });
  const all = selected == null;
  const catalog = useLsmExternalMcpServers();
  const servers = new Map((catalog.data?.servers ?? []).map((server) => [server.name, server]));
  const names = [...new Set([...servers.keys(), ...(selected ?? [])])].sort();
  const save = (value: string[] | null) =>
    setValue('mcp_servers', value, { shouldDirty: true, shouldValidate: true });

  return (
    <section aria-label={localize('com_lsm_external_mcp_title')} className="space-y-3">
      <h3 className="text-sm font-semibold text-text-primary">
        {localize('com_lsm_external_mcp_title')}
      </h3>
      <p className="text-xs text-text-secondary">{localize('com_lsm_external_mcp_help')}</p>
      <p className="text-xs text-text-secondary">
        Limits which enabled Control HTTP MCP integrations this Agent may discover or call. Tool
        calls require explicit approval.
      </p>
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={all}
          onChange={(event) => save(event.target.checked ? null : [])}
        />
        {localize('com_lsm_external_mcp_inherit')}
      </label>
      {catalog.isLoading && <p className="text-xs text-text-secondary">Loading servers…</p>}
      {catalog.isError && (
        <p role="alert" className="text-xs text-status-error">
          {localize('com_lsm_external_mcp_error')}
        </p>
      )}
      {catalog.data && names.length === 0 && (
        <p className="text-xs text-text-secondary">{localize('com_lsm_external_mcp_empty')}</p>
      )}
      {names.map((name) => {
        const enabled = servers.get(name)?.enabled === true;
        const checked = all ? enabled : selected.includes(name);
        return (
          <label key={name} className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              aria-label={name}
              checked={checked}
              disabled={all || (!enabled && !checked)}
              onChange={(event) => {
                if (all) return;
                save(
                  event.target.checked
                    ? [...selected, name]
                    : selected.filter((item) => item !== name),
                );
              }}
            />
            <span>{name}</span>
            <span className="text-xs text-text-secondary">
              {localize(enabled ? 'com_lsm_external_mcp_enabled' : 'com_lsm_external_mcp_disabled')}
            </span>
          </label>
        );
      })}
      <a
        className="text-sm underline"
        href={nativeControlUrl('settings')}
        target="_blank"
        rel="noopener noreferrer"
      >
        Manage MCP integrations in Workgate
      </a>
    </section>
  );
}

export function ExternalMcpServerList({
  query,
  selected,
  onToggle,
  onInherit,
  disabled = false,
  search = '',
  showAgentHelp = true,
}: {
  query: ReturnType<typeof useLsmExternalMcpServers>;
  selected: string[] | null | undefined;
  onToggle: (name: string, enabled: boolean) => void;
  onInherit: () => void;
  disabled?: boolean;
  search?: string;
  showAgentHelp?: boolean;
}) {
  const localize = useLocalize();
  const { data, isLoading, isError } = query;
  return (
    <section aria-label={localize('com_lsm_external_mcp_title')} className="space-y-2">
      <div>
        <h3 className="text-sm font-semibold text-text-primary">
          {localize('com_lsm_external_mcp_title')}
        </h3>
        {showAgentHelp && (
          <p className="mt-1 text-xs text-text-secondary">
            {localize('com_lsm_external_mcp_help')}
          </p>
        )}
      </div>
      {selected !== null && selected !== undefined && (
        <button
          type="button"
          className="text-xs text-text-secondary underline"
          disabled={disabled || isError || isLoading}
          onClick={onInherit}
        >
          {localize('com_lsm_external_mcp_inherit')}
        </button>
      )}
      {isLoading && (
        <p className="text-xs text-text-secondary">{localize('com_lsm_agent_machine_loading')}</p>
      )}
      {isError && (
        <p role="alert" className="text-xs text-status-error">
          {localize('com_lsm_external_mcp_error')}
        </p>
      )}
      {!isLoading && !isError && data?.servers.length === 0 && (
        <p className="text-xs text-text-secondary">{localize('com_lsm_external_mcp_empty')}</p>
      )}
      {(data?.servers ?? [])
        .filter((server) => server.name.toLowerCase().includes(search.toLowerCase()))
        .map((server) => (
          <div
            key={server.name}
            className="flex items-center justify-between gap-3 rounded-lg border border-border-light bg-surface-secondary px-3 py-2"
          >
            <div className="min-w-0">
              <div className="truncate text-sm font-medium text-text-primary" title={server.name}>
                {server.name}
              </div>
              {(server.transport != null || server.plane != null) && (
                <div className="text-xs text-text-secondary">
                  {server.transport ?? server.plane}
                  {typeof server.tool_count === 'number'
                    ? ` · ${server.tool_count} ${localize('com_lsm_external_mcp_tools')}`
                    : ''}
                </div>
              )}
            </div>
            <label className="flex shrink-0 items-center gap-2 text-xs text-text-secondary">
              <input
                type="checkbox"
                aria-label={server.name}
                checked={isExternalMcpSelected(server, selected)}
                disabled={disabled || !server.enabled || isError}
                onChange={(event) => onToggle(server.name, event.target.checked)}
              />
              {localize(
                isExternalMcpSelected(server, selected)
                  ? 'com_lsm_external_mcp_enabled'
                  : 'com_lsm_external_mcp_disabled',
              )}
            </label>
          </div>
        ))}
    </section>
  );
}
