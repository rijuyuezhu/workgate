import { nativeControlUrl } from '~/components/LSM/nativeControl';
import { useLocalize } from '~/hooks';

/** Workgate integration ownership is Controller/Executor based; it is not
 * LibreChat's agent-local server allowlist. Use the native manager. */
export default function LsmExternalMcpServers() {
  const localize = useLocalize();
  return (
    <section aria-label={localize('com_lsm_external_mcp_title')} className="space-y-2">
      <h3 className="text-sm font-semibold text-text-primary">
        {localize('com_lsm_external_mcp_title')}
      </h3>
      <p className="text-xs text-text-secondary">
        Workgate manages MCP integrations in Control and Executor settings. Per-agent server
        selection is not available here.
      </p>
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
