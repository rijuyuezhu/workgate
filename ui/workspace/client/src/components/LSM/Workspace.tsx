import { useMemo, useState } from 'react';
import {
  Activity,
  Blocks,
  ExternalLink,
  FileText,
  Folder,
  FolderOpen,
  Monitor,
  RefreshCw,
  Save,
  Server,
  ShieldCheck,
  TerminalSquare,
} from 'lucide-react';
import useLocalize from '~/hooks/useLocalize';
import { asText, formatBytes, write, type Entry, type MachineRow } from './api';
import Desktop from './Desktop';
import { useControllerQuery } from './hooks';
import { nativeControlUrl } from './nativeControl';
import Operations from './Operations';
import WorkspaceJobs from './WorkspaceJobs';
import { resolveWorkspaceMachine, workspaceMachineNames } from './workspaceMachines';
import WorkspaceTerminal from './WorkspaceTerminal';

type WorkspaceTab = 'files' | 'terminals' | 'jobs' | 'desktop' | 'sessions' | 'remotes' | 'audit';

const SECTION_MAP: Record<string, WorkspaceTab> = {
  workspace: 'files',
  overview: 'files',
  files: 'files',
  terminals: 'terminals',
  jobs: 'jobs',
  desktop: 'desktop',
  sessions: 'sessions',
  remotes: 'remotes',
  audit: 'audit',
};

const TABS: ReadonlyArray<{ id: WorkspaceTab; labelKey: string; icon: typeof FolderOpen }> = [
  { id: 'files', labelKey: 'com_lsm_section_files', icon: FolderOpen },
  { id: 'terminals', labelKey: 'com_lsm_section_terminals', icon: TerminalSquare },
  { id: 'jobs', labelKey: 'com_lsm_workspace_jobs', icon: Activity },
  { id: 'desktop', labelKey: 'com_lsm_section_desktop', icon: Monitor },
  { id: 'sessions', labelKey: 'com_lsm_section_sessions', icon: Blocks },
  { id: 'remotes', labelKey: 'com_lsm_section_remotes', icon: Server },
  { id: 'audit', labelKey: 'com_lsm_section_audit', icon: ShieldCheck },
];

const btn =
  'inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors hover:bg-surface-hover disabled:opacity-40';

export default function Workspace({ initialSection }: { initialSection?: string }) {
  const localize = useLocalize();
  const [tab, setTab] = useState<WorkspaceTab>(
    () => SECTION_MAP[initialSection ?? 'workspace'] ?? 'files',
  );
  const [selectedMachine, setSelectedMachine] = useState('');
  const [cwd, setCwd] = useState('');
  const [selectedFile, setSelectedFile] = useState('');
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [fileError, setFileError] = useState('');

  const machinesQuery = useControllerQuery<{ machines?: MachineRow[] }>('machines', {}, { refetchInterval: 15000 });
  const machines = useMemo(() => machinesQuery.data?.machines ?? [], [machinesQuery.data]);
  const machineNames = useMemo(() => workspaceMachineNames(machines), [machines]);
  const machine = useMemo(
    () => resolveWorkspaceMachine(machines, selectedMachine),
    [machines, selectedMachine],
  );

  const filesQuery = useControllerQuery<{ path?: string; entries?: Entry[] }>(
    'files',
    { machine, path: cwd },
    { enabled: tab === 'files' && !!machine },
  );
  const entries = filesQuery.data?.entries ?? [];

  const fileContent = useControllerQuery<{ content?: string; text?: string; path?: string }>(
    'files/read',
    { machine, path: selectedFile },
    { enabled: tab === 'files' && !!machine && !!selectedFile },
  );
  const loadedText = fileContent.data?.content ?? fileContent.data?.text ?? '';
  const editorValue = draft !== null ? draft : loadedText;

  const saveFile = async () => {
    if (!machine || !selectedFile || draft === null) {
      return;
    }
    setSaving(true);
    setFileError('');
    try {
      await write('files/write', { machine, path: selectedFile, content: draft });
      setDraft(null);
      await fileContent.refetch();
    } catch (e) {
      setFileError(String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <main className="flex h-full min-h-0 min-w-0 flex-col bg-surface-primary text-text-primary">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border-light bg-surface-primary px-4 py-2.5">
        <div className="flex items-center gap-2">
          <h1 className="text-sm font-semibold">{localize('com_lsm_workspace')}</h1>
          <select
            aria-label={localize('com_lsm_section_remotes')}
            value={machine}
            disabled={!machineNames.length}
            onChange={(e) => {
              setSelectedMachine(e.target.value);
              setCwd('');
              setSelectedFile('');
              setDraft(null);
            }}
            className="rounded-lg border border-border-light bg-surface-secondary px-2 py-1 text-xs text-text-primary"
          >
            {!machine && (
              <option value="">
                {localize(machinesQuery.isLoading ? 'com_lsm_loading' : 'com_lsm_agent_machine_empty')}
              </option>
            )}
            {machineNames.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </div>
        <nav aria-label={localize('com_lsm_workspace')} className="flex flex-wrap items-center gap-1">
          {TABS.map(({ id, labelKey, icon: Icon }) => (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={
                btn +
                (tab === id
                  ? ' bg-surface-active-alt text-text-primary'
                  : ' text-text-secondary')
              }
            >
              <Icon size={14} />
              <span>{localize(labelKey)}</span>
            </button>
          ))}
          <a
            href={nativeControlUrl(tab)}
            className={btn + ' text-text-secondary'}
            title="Workgate Control"
          >
            <ExternalLink size={14} />
          </a>
        </nav>
      </header>

      <div className="min-h-0 flex-1 overflow-hidden">
        {tab === 'files' && (
          <div className="flex h-full min-h-0 text-xs">
            <aside className="flex w-56 shrink-0 flex-col border-r border-border-light sm:w-72">
              <div className="flex shrink-0 items-center gap-1 border-b border-border-light px-2 py-1.5">
                <input
                  type="text"
                  value={cwd}
                  disabled={!machine}
                  onChange={(e) => setCwd(e.target.value)}
                  placeholder="/"
                  className="min-w-0 flex-1 rounded border border-border-light bg-surface-secondary px-2 py-1 font-mono text-xs"
                />
                <button
                  type="button"
                  className={btn}
                  disabled={!machine}
                  onClick={() => void filesQuery.refetch()}
                  title={localize('com_lsm_refresh')}
                >
                  <RefreshCw size={13} />
                </button>
              </div>
              <div className="min-h-0 flex-1 overflow-auto">
                {!!filesQuery.error && (
                  <p role="alert" className="p-2 text-status-error">
                    {String(filesQuery.error)}
                  </p>
                )}
                {!machine && (
                  <p className="p-2 text-text-secondary">
                    {localize(machinesQuery.isLoading ? 'com_lsm_loading' : 'com_lsm_agent_machine_empty')}
                  </p>
                )}
                {machine && !entries.length && !filesQuery.error && (
                  <p className="p-2 text-text-secondary">
                    {localize(filesQuery.isLoading ? 'com_lsm_loading' : 'com_lsm_nothing_to_display')}
                  </p>
                )}
                {entries.map((entry) => {
                  const isDir = entry.kind === 'dir' || entry.is_dir === true;
                  const entryPath = asText(entry.path || entry.name);
                  return (
                    <button
                      key={entryPath}
                      type="button"
                      onClick={() => {
                        if (isDir) {
                          setCwd(entryPath);
                        } else {
                          setSelectedFile(entryPath);
                          setDraft(null);
                          setFileError('');
                        }
                      }}
                      className={
                        'flex w-full items-center gap-2 px-2 py-1.5 text-left hover:bg-surface-hover ' +
                        (selectedFile === entryPath ? 'bg-surface-active-alt' : '')
                      }
                    >
                      {isDir ? <Folder size={14} className="shrink-0" /> : <FileText size={14} className="shrink-0" />}
                      <span className="min-w-0 flex-1 truncate">{asText(entry.name || entryPath)}</span>
                      {typeof entry.size === 'number' && !isDir && (
                        <span className="shrink-0 text-[11px] text-text-secondary">
                          {formatBytes(entry.size)}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
            </aside>
            <section className="flex min-w-0 flex-1 flex-col">
              <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border-light px-3 py-1.5">
                <span className="min-w-0 flex-1 truncate font-mono">
                  {selectedFile || localize('com_lsm_section_files')}
                </span>
                <button
                  type="button"
                  className={btn}
                  disabled={saving || !selectedFile || draft === null}
                  onClick={() => void saveFile()}
                >
                  <Save size={13} />
                  <span>{localize('com_ui_save')}</span>
                </button>
              </div>
              {!!(fileError || fileContent.error) && (
                <p role="alert" className="shrink-0 px-3 py-1 text-status-error">
                  {fileError || String(fileContent.error)}
                </p>
              )}
              <textarea
                value={editorValue}
                onChange={(e) => setDraft(e.target.value)}
                disabled={!selectedFile}
                spellCheck={false}
                className="min-h-0 flex-1 resize-none bg-surface-primary-alt p-3 font-mono text-xs text-text-primary focus:outline-none"
              />
            </section>
          </div>
        )}
        {tab === 'terminals' &&
          (machine ? (
            <WorkspaceTerminal key={machine} machine={machine} />
          ) : (
            <p className="p-4 text-xs text-text-secondary">
              {localize(machinesQuery.isLoading ? 'com_lsm_loading' : 'com_lsm_agent_machine_empty')}
            </p>
          ))}
        {tab === 'jobs' &&
          (machine ? (
            <WorkspaceJobs key={machine} machine={machine} />
          ) : (
            <p className="p-4 text-xs text-text-secondary">
              {localize(machinesQuery.isLoading ? 'com_lsm_loading' : 'com_lsm_agent_machine_empty')}
            </p>
          ))}
        {tab === 'desktop' && (
          <div className="h-full overflow-auto p-4">
            <Desktop />
          </div>
        )}
        {(tab === 'sessions' || tab === 'remotes' || tab === 'audit') && (
          <div className="h-full overflow-auto p-4">
            <Operations key={tab} section={tab} />
          </div>
        )}
      </div>
    </main>
  );
}
