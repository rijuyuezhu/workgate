import { useEffect } from 'react';
import { useParams } from 'react-router-dom';
import {
  Blocks,
  FolderOpen,
  LayoutDashboard,
  Server,
  TerminalSquare,
  ShieldCheck,
} from 'lucide-react';
import useLocalize from '~/hooks/useLocalize';
import { nativeControlUrl } from './nativeControl';

const sections = [
  { id: 'overview', titleKey: 'com_lsm_section_overview', icon: LayoutDashboard },
  { id: 'files', titleKey: 'com_lsm_section_files', icon: FolderOpen },
  { id: 'terminals', titleKey: 'com_lsm_section_terminals', icon: TerminalSquare },
  { id: 'sessions', titleKey: 'com_lsm_section_sessions', icon: Blocks },
  { id: 'remotes', titleKey: 'com_lsm_section_remotes', icon: Server },
  { id: 'audit', titleKey: 'com_lsm_section_audit', icon: ShieldCheck },
] as const;

export function ControlSidebar() {
  const localize = useLocalize();
  return (
    <nav
      aria-label={localize('com_lsm_controller_sections')}
      className="flex flex-col gap-1 px-2 py-4"
    >
      {sections.map(({ id, titleKey, icon: Icon }) => (
        <a
          key={id}
          href={nativeControlUrl(id)}
          className="flex items-center gap-3 rounded-lg px-3 py-2 text-sm hover:bg-surface-hover"
        >
          <Icon size={17} />
          {localize(titleKey)}
        </a>
      ))}
    </nav>
  );
}

/** Legacy workspace Control URLs enter the one native Workgate Control UI. */
export default function Control() {
  const { section = 'overview' } = useParams<{ section: string }>();
  const href = nativeControlUrl(section);
  useEffect(() => {
    window.location.replace(href);
  }, [href]);
  return (
    <main className="p-6">
      <a className="underline" href={href}>
        Open Workgate Control
      </a>
    </main>
  );
}
