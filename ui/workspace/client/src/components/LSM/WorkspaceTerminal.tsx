import { useCallback, useEffect, useRef, useState } from 'react';
import { RefreshCw, Send, Square } from 'lucide-react';
import useLocalize from '~/hooks/useLocalize';
import { asText, write, type RecordValue } from './api';
import { useControllerQuery } from './hooks';

type TerminalRow = RecordValue & {
  shell_id?: string;
  session_id?: string;
  name?: string;
  status?: string;
  cwd?: string;
};

const button = 'rounded px-2 py-1 text-xs hover:bg-surface-hover disabled:opacity-40';

export default function WorkspaceTerminal({ machine }: { machine: string }) {
  const localize = useLocalize();
  const [selected, setSelected] = useState('');
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const outputRef = useRef<HTMLPreElement | null>(null);

  const list = useControllerQuery<{ terminals?: TerminalRow[]; shells?: TerminalRow[] }>(
    'terminals',
    { machine },
    { refetchInterval: 5000 },
  );
  const rows = list.data?.terminals ?? list.data?.shells ?? [];
  const activeId = rows.some((row) => row.shell_id === selected)
    ? selected
    : rows[0]?.shell_id || '';
  const activeRow = rows.find((row) => row.shell_id === activeId);

  const output = useControllerQuery<{ output?: string }>(
    'terminals/output',
    { machine, shell_id: activeId, lines: 200 },
    { enabled: !!activeId, refetchInterval: 2000 },
  );

  useEffect(() => {
    if (outputRef.current) {
      outputRef.current.scrollTop = outputRef.current.scrollHeight;
    }
  }, [output.data?.output]);

  const sendInput = useCallback(async () => {
    if (!activeId || !input) {
      return;
    }
    setBusy(true);
    setError('');
    try {
      await write('terminals/input', {
        machine,
        shell_id: activeId,
        input: input + '\n',
      });
      setInput('');
      await output.refetch();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }, [activeId, input, machine, output]);

  const stopShell = useCallback(async () => {
    if (!activeId || !window.confirm(localize('com_lsm_stop') + ' ' + activeId + '?')) {
      return;
    }
    setBusy(true);
    setError('');
    try {
      await write('terminals/stop', { machine, shell_id: activeId });
      await list.refetch();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }, [activeId, list, localize, machine]);

  return (
    <div className="flex h-full min-h-0 flex-col text-xs">
      {!!(error || list.error || output.error) && (
        <p role="alert" className="shrink-0 px-2 py-1 text-status-error">
          {error || String(list.error || output.error)}
        </p>
      )}
      <div className="flex min-h-0 flex-1">
        <aside className="flex w-44 shrink-0 flex-col border-r border-border-light sm:w-60">
          <div className="flex shrink-0 items-center justify-between border-b border-border-light px-2 py-1">
            <span className="font-medium">{localize('com_lsm_section_terminals')}</span>
            <button
              className={button}
              title={localize('com_lsm_refresh')}
              onClick={() => void list.refetch()}
            >
              <RefreshCw size={14} />
            </button>
          </div>
          <div className="min-h-0 flex-1 overflow-auto">
            {!rows.length && (
              <p className="p-2 text-text-secondary">
                {localize(list.isLoading ? 'com_lsm_loading' : 'com_lsm_nothing_to_display')}
              </p>
            )}
            {rows.map((row, index) => (
              <button
                key={row.shell_id || index}
                disabled={!row.shell_id}
                className={
                  'block w-full px-2 py-2 text-left hover:bg-surface-hover ' +
                  (row.shell_id === activeId ? 'bg-surface-active-alt' : '')
                }
                onClick={() => setSelected(row.shell_id || '')}
              >
                <div className="truncate font-medium">
                  {asText(row.name || row.shell_id)}
                </div>
                <div className="truncate text-text-secondary">
                  {asText(row.cwd || row.status || '')}
                </div>
              </button>
            ))}
          </div>
        </aside>
        <section className="flex min-w-0 flex-1 flex-col">
          <header className="flex shrink-0 items-center gap-1 border-b border-border-light px-2 py-1">
            <span className="min-w-0 flex-1 truncate font-medium">
              {activeRow
                ? asText(activeRow.name || activeRow.shell_id)
                : localize('com_lsm_section_terminals')}
            </span>
            <button
              className={button}
              title={localize('com_lsm_stop')}
              aria-label={localize('com_lsm_stop')}
              disabled={busy || !activeId}
              onClick={() => void stopShell()}
            >
              <Square size={14} />
            </button>
          </header>
          <pre
            ref={outputRef}
            className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-all bg-surface-primary-alt p-2 font-mono"
          >
            {output.data?.output || ''}
          </pre>
          <form
            className="flex shrink-0 items-center gap-1 border-t border-border-light p-1.5"
            onSubmit={(e) => {
              e.preventDefault();
              void sendInput();
            }}
          >
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={busy || !activeId}
              placeholder={localize('com_lsm_section_terminals')}
              className="min-w-0 flex-1 rounded border border-border-light bg-surface-primary px-2 py-1 font-mono text-xs text-text-primary focus:outline-none"
            />
            <button
              type="submit"
              className={button}
              disabled={busy || !activeId || !input}
              aria-label="Send"
            >
              <Send size={14} />
            </button>
          </form>
        </section>
      </div>
    </div>
  );
}
