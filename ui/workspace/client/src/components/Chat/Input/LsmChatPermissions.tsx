import { RotateCcw } from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import ApprovalModeSetting from '../approval/ApprovalModeSetting';
import { request } from 'librechat-data-provider';
import useLocalize from '~/hooks/useLocalize';

type Access = 'none' | 'read' | 'write';
type Scope = 'global' | 'project' | 'chat';
type Policy = { machines: Record<string, Access>; effective: Record<string, Access> };
type ChatPolicy = Policy & { authorized: Record<string, Access>; projectId: string | null };
type Project = { _id: string; name: string };

const levels = [
  { value: 'none', label: 'com_lsm_permission_none' },
  { value: 'read', label: 'com_lsm_permission_read' },
  { value: 'write', label: 'com_lsm_permission_write' },
] as const;

function MachineAccessRow({
  machine,
  status,
  explicit,
  inherited,
  canInherit,
  disabled,
  onChange,
}: {
  machine: string;
  status?: string;
  explicit?: Access;
  inherited: Access;
  canInherit: boolean;
  disabled: boolean;
  onChange: (next: Access | 'inherit') => void;
}) {
  const localize = useLocalize();
  const effective = explicit ?? inherited;
  const inheritedLabel = localize(levels.find((level) => level.value === inherited)?.label ?? 'com_lsm_permission_none');
  return (
    <div className="flex min-w-0 items-center justify-between gap-2 rounded-lg py-2">
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm font-medium text-text-primary" title={machine}>
          {machine}
        </div>
        <div className="mt-0.5 text-[11px] text-text-secondary">
          {canInherit && explicit === undefined
            ? localize('com_lsm_permission_inherited', { access: inheritedLabel })
            : status === 'offline'
              ? localize('com_lsm_permission_offline')
              : status === 'disabled'
                ? localize('com_lsm_permission_disabled')
                : machine === 'local'
                  ? localize('com_lsm_permission_local')
                  : localize('com_lsm_permission_custom')}
        </div>
      </div>
      <div role="group" aria-label={localize('com_lsm_permission_machine_label', { machine })}
        className="flex shrink-0 items-center gap-0.5 rounded-lg bg-surface-tertiary p-0.5">
        {levels.map(({ value, label }) => (
          <button type="button" key={value}
            aria-label={localize('com_lsm_permission_access_label', { machine, access: localize(label) })}
            aria-pressed={effective === value}
            disabled={disabled}
            onClick={() => onChange(value)}
            className={`min-w-9 rounded-md px-2 py-1.5 text-xs transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-text-primary disabled:opacity-50 ${
              effective === value
                ? 'bg-surface-primary font-semibold text-text-primary shadow-sm'
                : 'text-text-secondary hover:bg-surface-hover hover:text-text-primary'
            }`}>
            {localize(label)}
          </button>
        ))}
      </div>
      {canInherit && (
        <button type="button" aria-label={localize('com_lsm_permission_reset_label', { machine })} title={localize('com_lsm_permission_inherit_default')}
          disabled={disabled || explicit === undefined} onClick={() => onChange('inherit')}
          className="flex size-7 shrink-0 items-center justify-center rounded-md text-text-secondary hover:bg-surface-hover hover:text-text-primary disabled:invisible">
          <RotateCcw size={14} aria-hidden="true" />
        </button>
      )}
    </div>
  );
}

/** A UI-only exposure preference. Tokens and OAuth scopes are never modified. */
/** Keep the unsent draft alive for the lifetime of the composer, not the dialog. */
export function useDraftMachinePermissions(
  conversationId?: string | null,
  projectId?: string | null,
  index = 0,
) {
  const client = useQueryClient();
  const hasChat = !!conversationId && !['new', 'new_conversation'].includes(conversationId);
  const draftKey = useMemo(
    () => ['lsm', 'draft-machine-permissions', index, projectId || ''],
    [index, projectId],
  );
  const draftQuery = useQuery<Record<string, Access>>({
    queryKey: draftKey,
    enabled: false,
    queryFn: async () => ({}),
  });
  useEffect(() => {
    if (hasChat) return;
    return () => {
      if (client.getQueryData(draftKey) !== undefined) client.setQueryData(draftKey, {});
    };
  }, [client, draftKey, hasChat]);
  return { draftKey, draftQuery };
}

export default function LsmChatPermissions({
  conversationId,
  projectId = null,
  draft,
}: {
  conversationId?: string | null;
  projectId?: string | null;
  draft?: ReturnType<typeof useDraftMachinePermissions>;
}) {
  const localize = useLocalize();
  const client = useQueryClient();
  const hasChat = !!conversationId && !['new', 'new_conversation'].includes(conversationId);
  const chatId = hasChat ? conversationId! : '';
  const open = true;
  void draft;
  const [scope, setScope] = useState<Scope>(hasChat ? 'chat' : projectId ? 'project' : 'global');
  const [selectedProjectId, setSelectedProjectId] = useState('');

  const chat = useQuery<ChatPolicy>({
    queryKey: ['lsm', 'native-machine-policy', chatId],
    queryFn: async () => {
      const path = `/api/ui/chat/conversations/${encodeURIComponent(chatId)}`;
      const [policy, conversation] = await Promise.all([
        request.get<Policy & { authorized: Record<string, Access> }>(path + '/permissions'),
        request.get<{ chatProjectId: string | null }>(path),
      ]);
      return { ...policy, projectId: conversation.chatProjectId };
    },
    enabled: open && hasChat,
    retry: false,
  });
  const associatedProject = (hasChat ? chat.data?.projectId : projectId) ?? '';
  const currentProject = selectedProjectId || associatedProject;
  const global = useQuery<Policy>({
    queryKey: ['lsm', 'permission-defaults'],
    queryFn: () => request.get('/api/ui/chat/settings/permissions'),
    enabled: open,
    retry: false,
  });
  const projects = useQuery<{ projects: Project[] }>({
    queryKey: ['lsm', 'permission-projects'],
    queryFn: async () => {
      const projects: Project[] = [];
      let cursor: string | null = null;
      do {
        const page: { projects: Project[]; nextCursor: string | null } = await request.get(
          '/api/ui/chat/projects?limit=200' + (cursor ? '&cursor=' + encodeURIComponent(cursor) : ''),
        );
        projects.push(...page.projects);
        cursor = page.nextCursor;
      } while (cursor);
      return { projects };
    },
    enabled: open && scope === 'project',
    retry: false,
  });
  const project = useQuery<Policy>({
    queryKey: ['lsm', 'permission-project', currentProject],
    queryFn: () => request.get(`/api/ui/chat/projects/${encodeURIComponent(currentProject)}/permissions`),
    enabled: open && !!currentProject,
    retry: false,
  });

  useEffect(() => {
    setScope(hasChat ? 'chat' : projectId ? 'project' : 'global');
    setSelectedProjectId('');
  }, [chatId, hasChat, projectId]);


  const active: Scope = scope === 'chat' && !hasChat ? (projectId ? 'project' : 'global') : scope;
  const selected = active === 'global' ? global : active === 'project' ? project : chat;
  const explicit = selected.data?.machines ?? {};
  const inherited: Record<string, Access> = active === 'global'
    ? global.data?.effective ?? {}
    : active === 'project'
      ? global.data?.effective ?? {}
      : associatedProject && currentProject === associatedProject
        ? project.data?.effective ?? global.data?.effective ?? {}
        : global.data?.effective ?? {};
  // Native policy effective keys are registered Executor identities, not
  // aliases or guessed local machines. Keep the server's authoritative map.
  const machineNames = useMemo(
    () => Object.keys(selected.data?.effective ?? {}).sort(),
    [selected.data],
  );

  const mutation = useMutation<Policy | ChatPolicy, Error, { url: string; value: Record<string, unknown> }>({
    mutationFn: ({ url, value }) => request.put(url, value),
    onSuccess: () => {
      void client.invalidateQueries(['lsm', 'permission-defaults']);
      void client.invalidateQueries(['lsm', 'permission-machines']);
      void client.invalidateQueries(['lsm', 'permission-project']);
      void client.invalidateQueries(['lsm', 'native-machine-policy']);
    },
  });
  const url = active === 'global' ? '/api/ui/chat/settings/permissions'
    : active === 'project' ? `/api/ui/chat/projects/${encodeURIComponent(currentProject)}/permissions`
      : `/api/ui/chat/conversations/${encodeURIComponent(chatId)}/permissions`;
  const disabled = mutation.isLoading || selected.isFetching || !selected.data ||
    (active === 'project' && !currentProject);

  const saveMachines = (machine: string, access: Access | 'inherit') => {
    if (disabled) return;
    const next = { ...explicit };
    if (access === 'inherit') delete next[machine];
    else next[machine] = access;
    const value = { machines: next };
    mutation.mutate({ url, value });
  };

  const projectName = projects.data?.projects.find((item) => item._id === associatedProject)?.name;
  const isUnavailable = selected.isError || global.isError ||
    (active === 'project' && (project.isError || projects.isError));

  return (
    <div className="space-y-2">
      <div className="flex shrink-0 gap-1 rounded-lg bg-surface-secondary p-1" role="group" aria-label={localize('com_lsm_permission_scope')}>
            {(['chat', 'project', 'global'] as const).filter((item) => item !== 'chat' || hasChat)
              .map((item) => (
                <button type="button" key={item} aria-pressed={active === item}
                  className={`flex-1 rounded-md px-2 py-2 text-xs transition-colors ${
                    active === item
                      ? 'bg-surface-primary font-semibold text-text-primary shadow-sm'
                      : 'text-text-secondary hover:bg-surface-hover hover:text-text-primary'
                  }`}
                  onClick={() => setScope(item)}>
                  {item === 'chat' ? localize('com_lsm_permission_chat') : item === 'project' ? localize('com_lsm_permission_project') : localize('com_lsm_permission_global')}
                </button>
              ))}
          </div>

          <div className="min-h-0 pt-3">
            {active === 'project' && (
              associatedProject ? (
                <div className="mb-3 rounded-lg bg-surface-secondary px-3 py-2 text-xs text-text-secondary">
                  {projectName || localize('com_lsm_permission_current_project')}
                </div>
              ) : (
                <label className="mb-3 block text-xs text-text-secondary">
                  {localize('com_lsm_permission_select_project')}
                  <select aria-label={localize('com_lsm_permission_select_project')} value={selectedProjectId}
                    onChange={(event) => setSelectedProjectId(event.target.value)}
                    className="mt-1 w-full rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm text-text-primary">
                    <option value="">{localize('com_lsm_permission_select_project_placeholder')}</option>
                    {(projects.data?.projects ?? []).map((item) =>
                      <option key={item._id} value={item._id}>{item.name}</option>)}
                  </select>
                </label>
              )
            )}
            {active === 'project' && !currentProject ? (
              <p className="py-4 text-center text-xs text-text-secondary">{localize('com_lsm_permission_select_project_help')}</p>
            ) : (
              <>
                <div className="mb-1 flex items-center justify-between">
                  <h3 className="text-xs font-semibold text-text-secondary">{localize('com_lsm_permission_machines')}</h3>
                  <span className="text-[11px] text-text-secondary">
                    {active === 'global' ? localize('com_lsm_permission_default_write') : localize('com_lsm_permission_inherit_help')}
                  </span>
                </div>
                {machineNames.length === 0 && !selected.isFetching && (
                  <p className="py-4 text-xs text-text-secondary">{localize('com_lsm_permission_empty')}</p>
                )}
                <div className="divide-y divide-border-light">
                  {machineNames.map((machine) => (
                    <MachineAccessRow key={machine} machine={machine}
                      explicit={explicit[machine]} inherited={explicit[machine] === undefined ? selected.data?.effective[machine] ?? 'none' : inherited[machine] ?? 'none'}
                      canInherit={active !== 'global'} disabled={disabled}
                      onChange={(next) => saveMachines(machine, next)} />
                  ))}
                </div>
                {active === 'chat' && chat.data?.authorized &&
                  Object.entries(chat.data.authorized).some(([id, level]) => level !== chat.data?.effective[id]) && (
                    <p className="mt-2 text-xs text-text-secondary">
                      {localize('com_lsm_permission_ceiling')}
                    </p>
                  )}
              </>
            )}
            {active === 'chat' && hasChat && <ApprovalModeSetting conversationId={chatId} />}
            {isUnavailable || mutation.isError ? (
              <p role="alert" className="mt-2 text-xs text-status-error">{localize('com_lsm_permission_error')}</p>
            ) : null}
            <p className="mt-3 text-[11px] text-text-secondary">
              {active === 'global' ? localize('com_lsm_permission_global_help') :
                active === 'project' ? localize('com_lsm_permission_project_help') :
                  localize('com_lsm_permission_chat_help')}
            </p>
      </div>
    </div>
  );
}
