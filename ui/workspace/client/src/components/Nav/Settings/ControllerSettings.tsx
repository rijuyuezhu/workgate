import { nativeControlUrl } from '~/components/LSM/nativeControl';

/** Configuration and integrations are owned by the existing Control UI. */
export default function ControllerSettings() {
  return (
    <section className="space-y-3 text-sm text-text-primary">
      <p>
        Manage Controller and Executor configuration, permissions and integrations in Workgate
        Control.
      </p>
      <a className="underline" href={nativeControlUrl('settings')}>
        Open Workgate Control settings
      </a>
    </section>
  );
}
