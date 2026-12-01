import { useQuery } from '@tanstack/react-query';
import { useFormContext, useWatch } from 'react-hook-form';
import { request } from 'librechat-data-provider';
import type { AgentForm } from '~/common';
import { nativeControlUrl } from '~/components/LSM/nativeControl';
import { useAuthContext, useLocalize } from '~/hooks';

type Server = { name: string; plane: 'control'; enabled: boolean };
type Catalog = { enabled: boolean; servers: Server[] };

/** Agent selection is a ceiling, not a server registration or an execution grant. */
export default function LsmExternalMcpServers() {
  const localize = useLocalize();
  const owner = useAuthContext().user?.id ?? '';
  const { control, setValue } = useFormContext<AgentForm>();
  const selected = useWatch({ control, name: 'mcp_servers' });
  const all = selected == null;
  const catalog = useQuery<Catalog>({
    queryKey: ['native', 'mcp-servers', owner],
    queryFn: () =>
      request.get(`/api/ui/chat/settings/mcp-servers?owner=${encodeURIComponent(owner)}`),
    enabled: !!owner,
    retry: false,
    refetchOnMount: 'always',
  });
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
