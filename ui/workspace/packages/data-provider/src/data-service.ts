import type { AxiosResponse } from 'axios';
import type { TFileConfig } from './file-config';
import type * as tl from './types/tools';
import type * as t from './types';
import * as permissions from './accessPermissions';
import * as endpoints from './api-endpoints';
import * as mcp from './types/mcpServers';
import * as qt from './types/queuedTurns';
import * as sch from './types/schedules';
import * as a from './types/assistants';
import * as m from './types/mutations';
import * as ag from './types/agents';
import * as q from './types/queries';
import * as sk from './types/skills';
import * as f from './types/files';
import * as config from './config';
import request from './request';
import * as s from './schemas';
import * as r from './roles';

export function revokeUserKey(name: string): Promise<unknown> {
  return request.delete(endpoints.revokeUserKey(name));
}

export function revokeAllUserKeys(): Promise<unknown> {
  return request.delete(endpoints.revokeAllUserKeys());
}

export function deleteUser(payload?: t.TDeleteUserRequest): Promise<unknown> {
  return request.deleteWithOptions(endpoints.deleteUser(), { data: payload });
}

export function getCodeEnvironments(): Promise<t.TCodeEnvironmentsResponse> {
  return request.get(endpoints.codeEnvironments());
}

export function getCodeEnvironmentStatus(id: string): Promise<t.TCodeEnvironmentStatusResponse> {
  return request.get(endpoints.codeEnvironmentStatus(id));
}

export function moveConversationCodeEnvironment({
  conversationId,
  from,
  to,
}: t.TCodeEnvironmentMoveRequest): Promise<t.TCodeEnvironmentMoveResponse> {
  return request.patch(endpoints.codeEnvironmentConversationDecision(conversationId), {
    from,
    to,
  });
}

export function pairCodeEnvironment(payload: {
  name: string;
  controlPlaneId: string;
}): Promise<t.TCodeEnvironmentPairingResponse> {
  return request.post(endpoints.codeEnvironmentPairings(), payload);
}

export function deleteCodeEnvironment(
  id: string,
): Promise<{ environment: t.TCodeEnvironmentSummary }> {
  return request.delete(endpoints.codeEnvironmentById(id));
}

export function updateCodeEnvironmentSettings({
  id,
  settings,
}: {
  id: string;
  settings: config.CodeEnvironmentUserSettings;
}): Promise<{ environment: t.TCodeEnvironmentSummary }> {
  return request.patch(endpoints.codeEnvironmentSettings(id), { settings });
}

function workspacePreferences(owner: string | undefined): string {
  if (!owner) throw new Error('Workgate session unavailable');
  return `/api/ui/chat/preferences?owner=${encodeURIComponent(owner)}`;
}

export async function getFavorites(owner: string | undefined): Promise<q.TUserFavorite[]> {
  const prefs = await request.get<{ favorites?: q.TUserFavorite[] }>(workspacePreferences(owner));
  return Array.isArray(prefs.favorites) ? prefs.favorites : [];
}

export async function updateFavorites(
  favorites: q.TUserFavorite[],
  owner: string | undefined,
): Promise<q.TUserFavorite[]> {
  const prefs = await request.patch(workspacePreferences(owner), { favorites });
  return prefs.favorites;
}

/** Combined Pinned-section display order: favorite and pinned-chat entry keys interleaved. */
export async function getPinnedOrder(owner: string | undefined): Promise<string[]> {
  const prefs = await request.get<{ pinnedOrder?: string[] }>(workspacePreferences(owner));
  return Array.isArray(prefs.pinnedOrder) ? prefs.pinnedOrder : [];
}

export async function updatePinnedOrder(
  pinnedOrder: string[],
  owner: string | undefined,
): Promise<string[]> {
  const prefs = await request.patch(workspacePreferences(owner), { pinnedOrder });
  return prefs.pinnedOrder;
}

/** Tool favorites — starred marketplace items (builtins, tools, MCP servers, skills). */
export function getToolFavorites(): Promise<q.TToolFavorite[]> {
  return request.get(endpoints.toolFavorites());
}

export function addToolFavorite(favorite: q.TToolFavorite): Promise<q.TToolFavorite> {
  return request.put(endpoints.toolFavorite(favorite.itemType, favorite.itemId));
}

export function removeToolFavorite(favorite: q.TToolFavorite): Promise<{ ok: boolean }> {
  return request.delete(endpoints.toolFavorite(favorite.itemType, favorite.itemId));
}

/** Per-user skill active/inactive overrides. */
export function getSkillStates(): Promise<sk.TSkillStatesResponse> {
  return request.get(endpoints.skillStates());
}

export function updateSkillStates(
  skillStates: sk.TSkillStatesResponse,
): Promise<sk.TSkillStatesResponse> {
  return request.post(endpoints.skillStates(), { skillStates });
}

export function getSharedMessages(shareId: string): Promise<t.TSharedMessagesResponse> {
  return request.get(endpoints.shareMessages(shareId));
}

export function getSharedStartupConfig(shareId: string): Promise<config.TSharedLinkStartupConfig> {
  return request.get(endpoints.sharedStartupConfig(shareId));
}

export const listSharedLinks = async (
  params: q.SharedLinksListParams,
): Promise<q.SharedLinksResponse> => {
  const { pageSize, sortBy, sortDirection, search, cursor } = params;

  return request.get(endpoints.getSharedLinks(pageSize, sortBy, sortDirection, search, cursor));
};

export function getSharedLink(conversationId: string): Promise<t.TSharedLinkGetResponse> {
  return request.get(endpoints.getSharedLink(conversationId));
}

export function createSharedLink(
  conversationId: string,
  targetMessageId?: string,
  snapshotFiles?: boolean,
): Promise<t.TSharedLinkResponse> {
  return request.post(endpoints.createSharedLink(conversationId), {
    targetMessageId,
    snapshotFiles,
  });
}

export function updateSharedLink(
  shareId: string,
  targetMessageId?: string,
  snapshotFiles?: boolean,
): Promise<t.TSharedLinkResponse> {
  return request.patch(endpoints.updateSharedLink(shareId), {
    targetMessageId,
    snapshotFiles,
  });
}

export function deleteSharedLink(shareId: string): Promise<m.TDeleteSharedLinkResponse> {
  return request.delete(endpoints.shareMessages(shareId));
}

export function updateUserKey(payload: t.TUpdateUserKeyRequest) {
  const { value } = payload;
  if (!value) {
    throw new Error('value is required');
  }

  return request.put(endpoints.keys(), payload);
}

export function getAgentApiKeys(): Promise<t.TAgentApiKeyListResponse> {
  return request.get(endpoints.apiKeys());
}

export function createAgentApiKey(
  payload: t.TAgentApiKeyCreateRequest,
): Promise<t.TAgentApiKeyCreateResponse> {
  return request.post(endpoints.apiKeys(), payload);
}

export function deleteAgentApiKey(id: string): Promise<void> {
  return request.delete(endpoints.apiKeyById(id));
}

export function getPresets(): Promise<s.TPreset[]> {
  return request.get(endpoints.presets());
}

export function createPreset(payload: s.TPreset): Promise<s.TPreset> {
  return request.post(endpoints.presets(), payload);
}

export function updatePreset(payload: s.TPreset): Promise<s.TPreset> {
  return request.post(endpoints.presets(), payload);
}

export function deletePreset(arg: s.TPreset | undefined): Promise<m.PresetDeleteResponse> {
  return request.post(endpoints.deletePreset(), arg);
}

export function getSearchEnabled(): Promise<boolean> {
  return Promise.resolve(true); // Native Hosted Chat always provides owner-scoped search.
}

export function getUser(): Promise<t.TUser> {
  return request.get(endpoints.user());
}

export function updateUserPreferences(
  preferences: t.TUpdateUserPreferencesRequest,
): Promise<t.TUpdateUserPreferencesResponse> {
  return request.patch(endpoints.userPreferences(), preferences);
}

export function getUserBalance(): Promise<t.TBalanceResponse> {
  return request.get(endpoints.balance());
}

export const updateTokenCount = (text: string) => {
  return request.post(endpoints.tokenizer(), { arg: text });
};

export const login = (payload: t.TLoginUser): Promise<t.TLoginResponse> => {
  return request.post(endpoints.login(), payload);
};

export const logout = (): Promise<m.TLogoutResponse> => {
  return request.post(endpoints.logout());
};

export const register = (payload: t.TRegisterUser) => {
  return request.post(endpoints.register(), payload);
};

export const userKeyQuery = (name: string): Promise<t.TCheckUserKeyResponse> =>
  request.get(endpoints.userKeyQuery(name));

export const getLoginGoogle = () => {
  return request.get(endpoints.loginGoogle());
};

export const requestPasswordReset = (
  payload: t.TRequestPasswordReset,
): Promise<t.TRequestPasswordResetResponse> => {
  return request.post(endpoints.requestPasswordReset(), payload);
};

export const resetPassword = (payload: t.TResetPassword) => {
  return request.post(endpoints.resetPassword(), payload);
};

export const verifyEmail = (payload: t.TVerifyEmail): Promise<t.VerifyEmailResponse> => {
  return request.post(endpoints.verifyEmail(), payload);
};

export const resendVerificationEmail = (
  payload: t.TResendVerificationEmail,
): Promise<t.VerifyEmailResponse> => {
  return request.post(endpoints.resendVerificationEmail(), payload);
};

export const getAvailablePlugins = (): Promise<s.TPlugin[]> => {
  return request.get(endpoints.plugins());
};

export const updateUserPlugins = (payload: t.TUpdateUserPlugins) => {
  return request.post(endpoints.userPlugins(), payload);
};

export const reinitializeMCPServer = (serverName: string): Promise<mcp.MCPReinitializeResponse> => {
  return request.post(endpoints.mcpReinitialize(serverName));
};

export const bindMCPOAuth = (serverName: string): Promise<{ success: boolean }> => {
  return request.post(endpoints.mcpOAuthBind(serverName));
};

export const bindActionOAuth = (actionId: string): Promise<{ success: boolean }> => {
  return request.post(endpoints.actionOAuthBind(actionId));
};

export const getMCPConnectionStatus = (): Promise<q.MCPConnectionStatusResponse> => {
  return request.get(endpoints.mcpConnectionStatus());
};

export const getMCPServerConnectionStatus = (
  serverName: string,
): Promise<q.MCPServerConnectionStatusResponse> => {
  return request.get(endpoints.mcpServerConnectionStatus(serverName));
};

export const getMCPAuthValues = (serverName: string): Promise<q.MCPAuthValuesResponse> => {
  return request.get(endpoints.mcpAuthValues(serverName));
};

export function cancelMCPOAuth(serverName: string): Promise<m.CancelMCPOAuthResponse> {
  return request.post(endpoints.cancelMCPOAuth(serverName), {});
}

export function getMCPOAuthStatus(flowId: string): Promise<mcp.MCPOAuthStatusResponse> {
  return request.get(endpoints.mcpOAuthStatus(flowId));
}

/* Config */

export type StartupConfigOptions = {
  context?: config.StartupConfigContext;
};

/** The native UI has one authentication system. Unsupported upstream features
 * stay disabled until their Workgate transport is connected. */
export const getStartupConfig = async (
  _options?: StartupConfigOptions,
): Promise<config.TStartupConfig> => ({
  appTitle: 'Workgate',
  serverDomain: typeof window === 'undefined' ? '' : window.location.origin,
  discordLoginEnabled: false,
  facebookLoginEnabled: false,
  githubLoginEnabled: false,
  googleLoginEnabled: false,
  openidLoginEnabled: false,
  appleLoginEnabled: false,
  samlLoginEnabled: false,
  openidLabel: '',
  openidImageUrl: '',
  openidAutoRedirect: false,
  samlLabel: '',
  samlImageUrl: '',
  emailLoginEnabled: false,
  registrationEnabled: false,
  socialLoginEnabled: false,
  passwordResetEnabled: false,
  emailEnabled: false,
  showBirthdayIcon: false,
  helpAndFaqURL: '',
  sharedLinksEnabled: false,
  publicSharedLinksEnabled: false,
  allowAccountDeletion: false,
  interface: { ...config.getConfigDefaults().interface, presets: false },
});

type NativeProvider = {
  name?: string;
  provider: string;
  configured: boolean;
  models: string[];
  model_contexts?: Record<string, number>;
};

async function nativeProviders(): Promise<NativeProvider[]> {
  const result = await request.get<{ providers: NativeProvider[] }>('/api/ui/chat/providers');
  return result.providers.filter((profile) => profile.configured && profile.models.length > 0);
}

function nativeEndpoint(profile: NativeProvider): string {
  return profile.name ?? (profile.provider === 'openai' ? 'openAI' : profile.provider);
}

export const getAIEndpoints = async (): Promise<t.TEndpointsConfig> => {
  const profiles = await nativeProviders();
  const endpoints = Object.fromEntries(profiles.map((profile, order) => {
    const endpoint = nativeEndpoint(profile);
    return [endpoint, {
      order,
      name: endpoint,
      type: profile.name ? s.EModelEndpoint.custom : endpoint as s.EModelEndpoint,
      userProvide: false,
      userProvideURL: false,
      disableBuilder: true,
    }];
  }));
  return {
    ...endpoints,
    [s.EModelEndpoint.agents]: {
      order: profiles.length,
      name: s.EModelEndpoint.agents,
      type: s.EModelEndpoint.agents,
      disableBuilder: false,
      capabilities: [],
    },
  };
};

export const getTokenConfig = async (): Promise<t.TTokenConfigMap> =>
  Object.fromEntries((await nativeProviders()).map((profile) => [
    nativeEndpoint(profile),
    Object.fromEntries(profile.models.flatMap((model) => {
      const context = profile.model_contexts?.[model];
      return typeof context === 'number' && context > 0 ? [[model, { context }]] : [];
    })),
  ]));

export const getModels = async (): Promise<t.TModelsConfig> =>
  Object.fromEntries((await nativeProviders()).map((profile) => [
    nativeEndpoint(profile), profile.models,
  ]));

/* Assistants */

export const createAssistant = ({
  version,
  ...data
}: a.AssistantCreateParams): Promise<a.Assistant> => {
  return request.post(endpoints.assistants({ version }), data);
};

export const getAssistantById = ({
  endpoint,
  assistant_id,
  version,
}: {
  endpoint: s.AssistantsEndpoint;
  assistant_id: string;
  version: number | string | number;
}): Promise<a.Assistant> => {
  return request.get(
    endpoints.assistants({
      path: assistant_id,
      endpoint,
      version,
    }),
  );
};

export const updateAssistant = ({
  assistant_id,
  data,
  version,
}: {
  assistant_id: string;
  data: a.AssistantUpdateParams;
  version: number | string;
}): Promise<a.Assistant> => {
  return request.patch(
    endpoints.assistants({
      path: assistant_id,
      version,
    }),
    data,
  );
};

export const deleteAssistant = ({
  assistant_id,
  model,
  endpoint,
  version,
}: m.DeleteAssistantBody & { version: number | string }): Promise<void> => {
  return request.delete(
    endpoints.assistants({
      path: assistant_id,
      options: { model, endpoint },
      version,
    }),
  );
};

export const listAssistants = (
  params: a.AssistantListParams,
  version: number | string,
): Promise<a.AssistantListResponse> => {
  return request.get(
    endpoints.assistants({
      version,
      options: params,
    }),
  );
};

export function getAssistantDocs({
  endpoint,
  version,
}: {
  endpoint: s.AssistantsEndpoint | string;
  version: number | string;
}): Promise<a.AssistantDocument[]> {
  if (!s.isAssistantsEndpoint(endpoint)) {
    return Promise.resolve([]);
  }
  return request.get(
    endpoints.assistants({
      path: 'documents',
      version,
      options: { endpoint },
      endpoint: endpoint as s.AssistantsEndpoint,
    }),
  );
}

/* Tools */

export const getAvailableTools = (
  _endpoint: s.AssistantsEndpoint | s.EModelEndpoint.agents,
  version?: number | string,
): Promise<s.TPlugin[]> => {
  let path = '';
  if (s.isAssistantsEndpoint(_endpoint)) {
    const endpoint = _endpoint as s.AssistantsEndpoint;
    path = endpoints.assistants({
      path: 'tools',
      endpoint: endpoint,
      version: version ?? config.defaultAssistantsVersion[endpoint],
    });
  } else {
    path = endpoints.agents({
      path: 'tools',
    });
  }

  return request.get(path);
};

/* MCP Tools - Decoupled from regular tools */

export const getMCPTools = (): Promise<q.MCPServersResponse> => {
  return request.get(endpoints.mcp.tools);
};

export const getVerifyAgentToolAuth = (
  params: q.VerifyToolAuthParams,
): Promise<q.VerifyToolAuthResponse> => {
  return request.get(
    endpoints.agents({
      path: `tools/${params.toolId}/auth`,
    }),
  );
};

export const callTool = <T extends m.ToolId>({
  toolId,
  toolParams,
}: {
  toolId: T;
  toolParams: m.ToolParams<T>;
}): Promise<m.ToolCallResponse> => {
  return request.post(
    endpoints.agents({
      path: `tools/${toolId}/call`,
    }),
    toolParams,
  );
};

export const getToolCalls = (params: q.GetToolCallParams): Promise<q.ToolCallResults> => {
  return request.get(
    endpoints.agents({
      path: 'tools/calls',
      options: params,
    }),
  );
};

/* Files */

export const getFiles = (): Promise<f.TFile[]> => {
  return request.get(endpoints.files());
};

/**
 * Poll the lifecycle of an inline file preview. Returns the smallest
 * shape needed to drive the UI:
 *   - `status` always present (defaults to `'ready'` server-side for
 *     legacy records that pre-date the field).
 *   - `text` and `textFormat` only when `status === 'ready'` and text
 *     was extracted (preserves the HTML-or-null security contract).
 *   - `previewError` only when `status === 'failed'`.
 *
 * Called from `useFilePreview`; React Query's `refetchInterval`
 * polls while `status === 'pending'` and stops on terminal status.
 */
export const getFilePreview = (fileId: string): Promise<f.TFilePreview> => {
  return request.get(endpoints.filePreview(fileId));
};

/** Preview status for a snapshotted file served through a shared link. */
export const getSharedFilePreview = (shareId: string, fileId: string): Promise<f.TFilePreview> => {
  return request.get(endpoints.sharedFilePreview(shareId, fileId));
};

export const getAgentFiles = (agentId: string): Promise<f.TFile[]> => {
  return request.get(endpoints.agentFiles(agentId));
};

export const getFileConfig = (): Promise<TFileConfig> => {
  return request.get(endpoints.fileConfig());
};

/** The native route owns file identity, paths, validation and publication.
 * Only the original file is sent; the temporary draft id stays client-side. */
export const uploadFile = async (
  data: FormData,
  signal?: AbortSignal | null,
  _sseEnabled = false,
): Promise<f.TFileUpload> => {
  const file = data.get('file');
  const temporary = data.get('file_id');
  if (!(file instanceof File) || data.getAll('file').length !== 1 ||
      typeof temporary !== 'string' || !temporary) {
    throw new Error('Exactly one attachment and a temporary draft id are required');
  }
  if (data.get('assistant_id')) throw new Error('Assistant attachments are not supported');
  const resource = data.get('tool_resource');
  const agentId = data.get('agent_id');
  const agentContext = typeof agentId === 'string' && agentId.length > 0 &&
    data.get('message_file') !== 'true';
  if (agentContext && resource !== 'context') {
    throw new Error('Only native agent context files are supported');
  }
  let filename: string;
  try { filename = decodeURIComponent(file.name); } catch { filename = file.name; }
  const form = new FormData();
  form.append('file', file, filename);
  const record: f.TFile = await request.postMultiPart(
    agentContext ? endpoints.agentFiles(agentId) : endpoints.fileUpload(),
    form,
    signal ? { signal } : undefined,
  );
  return { ...record, temp_file_id: temporary };
};

export const uploadImage = uploadFile;

/**
 * Marks uploaded files as used (owner-scoped TTL touch) so the upload-window
 * TTL cannot reap attachments held in a client-side queue during a long run.
 * Best-effort: callers fire-and-forget — send-time marking is the backstop.
 */
export const markFilesUsage = (_body: f.TFilesUsageBody): Promise<f.TFilesUsageResponse> => {
  // Native attachments have no upload-window TTL to extend.
  return Promise.resolve({ held: 0 });
};

/* actions */

export const updateAction = (data: m.UpdateActionVariables): Promise<m.UpdateActionResponse> => {
  const { assistant_id, version, ...body } = data;
  return request.post(
    endpoints.assistants({
      path: `actions/${assistant_id}`,
      version,
    }),
    body,
  );
};

export function getActions(): Promise<ag.Action[]> {
  return request.get(
    endpoints.agents({
      path: 'actions',
    }),
  );
}

export const deleteAction = async ({
  assistant_id,
  action_id,
  model,
  version,
  endpoint,
}: m.DeleteActionVariables & { version: number | string }): Promise<void> =>
  request.delete(
    endpoints.assistants({
      path: `actions/${assistant_id}/${action_id}/${model}`,
      version,
      endpoint,
    }),
  );

/**
 * Agents
 */

// The native Agent resource is owner-scoped and returns the complete editable
// configuration. There is no separate public/expanded Agent projection.
const projectNativeAgent = (agent: ag.Agent): ag.Agent => ({
  ...agent,
  provider: agent.provider === 'openai' ? 'openAI' : agent.provider,
});

function nativeAgentChanges<T extends ag.AgentCreateParams | ag.AgentUpdateParams>(data: T): T {
  return data.provider === 'openAI' ? { ...data, provider: 'openai' } : data;
}

export const createAgent = async (data: ag.AgentCreateParams): Promise<ag.Agent> =>
  projectNativeAgent(await request.post(endpoints.nativeAgents(), nativeAgentChanges(data)));

export const getAgentById = async ({ agent_id }: { agent_id: string }): Promise<ag.Agent> =>
  projectNativeAgent(await request.get(endpoints.nativeAgent(agent_id)));

export const getExpandedAgentById = getAgentById;

export const getAgentVersions = async ({ agent_id }: { agent_id: string }): Promise<ag.Agent[]> =>
  (await request.get<ag.Agent[]>(endpoints.nativeAgent(agent_id, 'versions'))).map(projectNativeAgent);

export const updateAgent = async ({
  agent_id,
  data,
}: {
  agent_id: string;
  data: ag.AgentUpdateParams;
}): Promise<ag.Agent> =>
  projectNativeAgent(await request.patch(endpoints.nativeAgent(agent_id), nativeAgentChanges(data)));

export const duplicateAgent = async ({
  agent_id,
}: m.DuplicateAgentBody): Promise<{ agent: ag.Agent; actions: ag.Action[] }> => {
  const result: {agent: ag.Agent; actions: ag.Action[]} = await request.post(
    endpoints.nativeAgent(agent_id, 'duplicate'),
  );
  return { ...result, agent: projectNativeAgent(result.agent) };
};

export const deleteAgent = async ({ agent_id }: m.DeleteAgentBody): Promise<void> => {
  await request.delete(endpoints.nativeAgent(agent_id));
};

export const listAgents = async (params: ag.AgentListParams): Promise<ag.AgentListResponse> => {
  const { requiredPermission, promoted, limit, search, category, cursor } = params;
  const supported = permissions.PermissionBits.VIEW | permissions.PermissionBits.EDIT | permissions.PermissionBits.DELETE;
  if ((requiredPermission & ~supported) !== 0 || promoted != null) {
    throw new Error('Native Agent lists are owner-scoped; sharing and promotion are not supported');
  }
  const result = await request.get<ag.AgentListResponse>(
    endpoints.nativeAgents({limit, search, category, cursor}),
  );
  return {...result, data: result.data.map(projectNativeAgent)};
};

export const revertAgentVersion = async ({ agent_id, version_index, version }: m.RevertAgentVersionVariables): Promise<ag.Agent> => {
  if ((version == null) === (version_index == null)) throw new Error('Exactly one Agent revision selector is required');
  return projectNativeAgent(await request.post(endpoints.nativeAgent(agent_id, 'revert'), version == null ? { version_index } : { version }));
};

/* Marketplace */

/**
 * Get agent categories with counts for marketplace tabs
 */
export const getAgentCategories = (): Promise<t.TMarketplaceCategory[]> => {
  return request.get(endpoints.agents({ path: 'categories' }));
};

/**
 * Unified marketplace agents endpoint with query string controls
 */
export const getMarketplaceAgents = (params: {
  requiredPermission: number;
  category?: string;
  search?: string;
  limit?: number;
  cursor?: string;
  promoted?: 0 | 1;
}): Promise<ag.AgentListResponse> => {
  return request.get(
    endpoints.agents({
      // path: 'marketplace',
      options: params,
    }),
  );
};

/* Tools */

export const getAvailableAgentTools = (): Promise<s.TPlugin[]> => {
  return request.get(
    endpoints.agents({
      path: 'tools',
    }),
  );
};

/* Actions */

export const updateAgentAction = (
  data: m.UpdateAgentActionVariables,
): Promise<m.UpdateAgentActionResponse> => {
  const { agent_id, ...body } = data;
  return request.post(
    endpoints.agents({
      path: `actions/${agent_id}`,
    }),
    body,
  );
};

export const deleteAgentAction = async ({
  agent_id,
  action_id,
}: m.DeleteAgentActionVariables): Promise<void> =>
  request.delete(
    endpoints.agents({
      path: `actions/${agent_id}/${action_id}`,
    }),
  );

/**
 * MCP Servers
 */

/**
 *
 * Ensure and List loaded mcp server configs from the cache Enriched with effective permissions.
 */
export const getMCPServers = async (): Promise<mcp.MCPServersListResponse> => {
  return request.get(endpoints.mcp.servers);
};

/**
 * Get a single MCP server by ID
 */
export const getMCPServer = async (serverName: string): Promise<mcp.MCPServerDBObjectResponse> => {
  return request.get(endpoints.mcpServer(serverName));
};

/**
 * Create a new MCP server
 */
export const createMCPServer = async (
  data: mcp.MCPServerCreateParams,
): Promise<mcp.MCPServerDBObjectResponse> => {
  return request.post(endpoints.mcp.servers, data);
};

/**
 * Update an existing MCP server
 */
export const updateMCPServer = async (
  serverName: string,
  data: mcp.MCPServerUpdateParams,
): Promise<mcp.MCPServerDBObjectResponse> => {
  return request.patch(endpoints.mcpServer(serverName), data);
};

/**
 * Delete an MCP server
 */
export const deleteMCPServer = async (serverName: string): Promise<{ success: boolean }> => {
  return request.delete(endpoints.mcpServer(serverName));
};

/**
 * Imports a conversations file.
 *
 * @param data - The FormData containing the file to import.
 * @returns A Promise that resolves to the import start response.
 */
export const importConversationsFile = (data: FormData): Promise<t.TImportResponse> => {
  return request.postMultiPart(endpoints.importConversation(), data);
};

export const uploadAvatar = (data: FormData): Promise<f.AvatarUploadResponse> => {
  return request.postMultiPart(endpoints.avatar(), data);
};

export const uploadAssistantAvatar = (data: m.AssistantAvatarVariables): Promise<a.Assistant> => {
  return request.postMultiPart(
    endpoints.assistants({
      isAvatar: true,
      path: `${data.assistant_id}/avatar`,
      options: { model: data.model, endpoint: data.endpoint },
      version: data.version,
    }),
    data.formData,
  );
};

export const uploadAgentAvatar = (data: m.AgentAvatarVariables): Promise<ag.Agent> => {
  return request.postMultiPart(
    `${endpoints.images()}/agents/${data.agent_id}/avatar`,
    data.formData,
  );
};

export const getFileDownload = async (userId: string, file_id: string): Promise<AxiosResponse> => {
  return request.getResponse(endpoints.fileDownload(userId, file_id), {
    responseType: 'blob',
    headers: {
      Accept: 'application/octet-stream',
    },
  });
};

export const getFileDownloadURL = async (
  _userId: string,
  _file_id: string,
): Promise<f.FileDownloadURLResponse> => {
  throw new Error('Native attachments require an authenticated blob download');
};

/** Blob download for a snapshotted file served through a shared link. */
export const getSharedFileDownload = async (
  shareId: string,
  file_id: string,
): Promise<AxiosResponse> => {
  return request.getResponse(endpoints.sharedFileDownload(shareId, file_id), {
    responseType: 'blob',
    headers: {
      Accept: 'application/octet-stream',
    },
  });
};

export const getCodeOutputDownload = async (url: string): Promise<AxiosResponse> => {
  return request.getResponse(url, {
    responseType: 'blob',
    headers: {
      Accept: 'application/octet-stream',
    },
  });
};

export const deleteFiles = async (payload: {
  files: f.BatchFile[];
  agent_id?: string;
  assistant_id?: string;
  tool_resource?: tl.EToolResources;
}): Promise<f.DeleteFilesResponse> => {
  if (payload.assistant_id) throw new Error('Assistant attachments are not supported');
  if (payload.agent_id && payload.tool_resource !== 'context') {
    throw new Error('Only native agent context files are supported');
  }
  const file_ids = Array.from(new Set(payload.files.map((file) => file.file_id)));
  const result = await request.deleteWithOptions(
    payload.agent_id ? endpoints.agentFiles(payload.agent_id) : endpoints.fileDelete(),
    { data: { file_ids } },
  ) as { deletedFileIds?: string[]; failedFileIds?: string[]; success?: boolean };
  return {
    message: 'Native attachment deletion',
    deletedFileIds: result.success === true ? file_ids : result.deletedFileIds ?? [],
    failedFileIds: result.failedFileIds ?? [],
  };
};

/* Speech */

export const speechToText = (data: FormData): Promise<f.SpeechToTextResponse> => {
  return request.postMultiPart(endpoints.speechToText(), data);
};

export const textToSpeech = (data: FormData): Promise<ArrayBuffer> => {
  return request.postTTS(endpoints.textToSpeechManual(), data);
};

export const getVoices = (): Promise<f.VoiceResponse> => {
  return request.get(endpoints.textToSpeechVoices());
};

export const getCustomConfigSpeech = (): Promise<t.TCustomConfigSpeechResponse> => {
  // Browser speech is local; WorkGate has no configured remote speech service.
  return Promise.resolve({ message: 'not_found', sttExternal: '', ttsExternal: '' });
};

/* conversations */

export function duplicateConversation(
  payload: t.TDuplicateConvoRequest,
): Promise<t.TDuplicateConvoResponse> {
  return request.post(endpoints.duplicateConversation(), payload);
}

export function forkConversation(payload: t.TForkConvoRequest): Promise<t.TForkConvoResponse> {
  return request.post(endpoints.forkConversation(), payload);
}

export function forkSharedConversation(
  shareId: string,
  targetMessageIndex?: number,
  shareRevision?: string,
): Promise<t.TForkConvoResponse> {
  return request.post(endpoints.forkSharedMessages(shareId), {
    targetMessageIndex,
    shareRevision,
  });
}

export function deleteConversation(payload: t.TDeleteConversationRequest): Promise<t.TDeleteConversationResponse> {
  if (!payload.conversationId) throw new Error('conversationId is required');
  return request.delete(endpoints.conversationById(payload.conversationId));
}

export function clearAllConversations(): Promise<unknown> {
  return request.delete(endpoints.deleteAllConversation());
}

export const listConversations = (
  params?: q.ConversationListParams,
): Promise<q.ConversationListResponse> => {
  return request.get(endpoints.conversations(params ?? {}));
};

export function getConversations(cursor: string): Promise<q.ConversationListResponse> {
  return listConversations({ cursor });
}

export function getConversationById(id: string): Promise<s.TConversation> {
  return request.get(endpoints.conversationById(id));
}

export function updateConversation(
  payload: t.TUpdateConversationRequest,
): Promise<t.TUpdateConversationResponse> {
  const {
    conversationId,
    chatProjectId,
    assistant_id,
    spec,
    endpointType: _endpointType,
    iconURL: _iconURL,
    modelLabel: _modelLabel,
    ...changes
  } = payload;
  // These presentation fields belong to the provider catalog, not conversation storage.
  // Unsupported execution selections must not silently become ordinary model requests.
  if (assistant_id || spec) {
    throw new Error('Assistant and model-spec selection is not supported by Workgate');
  }
  return request.patch(endpoints.conversationById(conversationId), {
    ...changes,
    ...(changes.model === '' ? { model: null } : {}),
    ...(chatProjectId !== undefined ? { projectId: chatProjectId } : {}),
  });
}

export function archiveConversation(
  payload: t.TArchiveConversationRequest,
): Promise<t.TArchiveConversationResponse> {
  return request.patch(endpoints.conversationById(payload.conversationId), {
    isArchived: payload.isArchived,
  });
}

export function archiveAllConversations(): Promise<t.TArchiveAllConversationsResponse> {
  return request.post(endpoints.archiveAllConversations(), {});
}

export function listProjects(params?: q.ProjectListParams): Promise<q.ProjectListResponse> {
  return request.get(endpoints.projects(params ?? {}));
}

export function createProject(payload: t.TCreateChatProjectRequest): Promise<t.TChatProject> {
  return request.post(endpoints.projects(), payload);
}

export function getProjectById(projectId: string): Promise<t.TChatProject> {
  return request.get(endpoints.projectById(projectId));
}

export function updateProject(payload: t.TUpdateChatProjectRequest): Promise<t.TChatProject> {
  const { projectId, ...data } = payload;
  return request.patch(endpoints.projectById(projectId), data);
}

export function deleteProject(projectId: string): Promise<t.TDeleteChatProjectResponse> {
  return request.delete(endpoints.projectById(projectId));
}

export function assignConversationToProject(
  payload: t.TAssignConversationToProjectRequest,
): Promise<t.TAssignConversationToProjectResponse> {
  const { conversationId, projectId } = payload;
  return request.put(endpoints.projectConversation(conversationId), {
    projectId,
  });
}

export function pinConversation(
  payload: t.TPinConversationRequest,
): Promise<t.TPinConversationResponse> {
  return request.patch(endpoints.conversationById(payload.conversationId), {
    pinned: payload.pinned,
  });
}

export function genTitle(payload: m.TGenTitleRequest): Promise<m.TGenTitleResponse> {
  return request.get(endpoints.genTitle(payload.conversationId));
}

export const listMessages = async (params: q.MessagesListParams = {}): Promise<q.MessagesListResponse> => {
  if (!params.search) return { messages: [], nextCursor: null };
  const page = await request.get<{ messages: NativeMessage[]; nextCursor: string | null }>(
    endpoints.nativeMessageSearch(params.search, params.cursor, params.pageSize),
  );
  return { messages: page.messages.map(projectMessage), nextCursor: page.nextCursor };
};

export function updateMessage(payload: t.TUpdateMessageRequest): Promise<unknown> {
  const { conversationId, messageId, text } = payload;
  if (!conversationId) {
    throw new Error('conversationId is required');
  }

  return request.put(endpoints.messages({ conversationId, messageId }), {
    text,
  });
}

export function updateMessageContent(payload: t.TUpdateMessageContent): Promise<unknown> {
  const { conversationId, messageId, index, text } = payload;
  if (!conversationId) {
    throw new Error('conversationId is required');
  }

  return request.put(endpoints.messages({ conversationId, messageId }), {
    text,
    index,
  });
}

export const editArtifact = async ({
  messageId,
  ...params
}: m.TEditArtifactRequest): Promise<m.TEditArtifactResponse> => {
  return request.post(endpoints.messagesArtifacts(messageId), params);
};

export const branchMessage = async (
  payload: m.TBranchMessageRequest,
): Promise<m.TBranchMessageResponse> => {
  return request.post(endpoints.messagesBranch(), payload);
};

type NativeMessage = Omit<s.TMessage, 'isCreatedByUser'> & {
  role: string;
  isCreatedByUser?: boolean;
};

function projectMessage(message: NativeMessage): s.TMessage {
  return {
    ...message,
    parentMessageId: message.parentMessageId ?? config.Constants.NO_PARENT,
    isCreatedByUser: message.isCreatedByUser ?? message.role === 'user',
  };
}

export async function getMessagesByConvoId(
  conversationId: string,
  compact = false,
): Promise<s.TMessage[]> {
  if (
    conversationId === config.Constants.NEW_CONVO ||
    conversationId === config.Constants.PENDING_CONVO
  ) {
    return [];
  }
  if (compact) {
    const rows: NativeMessage[] = await request.get(
      endpoints.conversationHistory(conversationId, undefined, true),
    );
    return rows.map(projectMessage);
  }
  // Native history is newest-page first, each page internally oldest first.
  // Preserve the complete branch graph for the existing React message tree.
  const pages: NativeMessage[][] = [];
  const seen = new Set<string>();
  let cursor: string | undefined;
  do {
    const page: { messages: NativeMessage[]; nextCursor: string | null } =
      await request.get(endpoints.conversationHistory(conversationId, cursor));
    pages.push(page.messages);
    cursor = page.nextCursor ?? undefined;
    if (cursor !== undefined) {
      if (seen.has(cursor)) throw new Error('Repeated conversation history cursor');
      seen.add(cursor);
    }
  } while (cursor !== undefined);
  return pages.reverse().flat().map(projectMessage);
}

export async function getHistoryBodies(
  conversationId: string,
  messageIds: string[],
): Promise<s.TMessage[]> {
  const rows: NativeMessage[] = await request.post(
    endpoints.conversationHistoryBodies(conversationId),
    { messageIds },
  );
  return rows.map(projectMessage);
}

export async function getMessageById(conversationId: string, messageId: string): Promise<s.TMessage[]> {
  return [projectMessage(await request.get<NativeMessage>(
    endpoints.conversationMessage(conversationId, messageId),
  ))];
}

export function getParentSubagents(parentConversationId: string): Promise<t.ParentSubagentIndex> {
  return request.get(endpoints.parentSubagents(parentConversationId));
}

export function getSubagentThread(
  parentConversationId: string,
  threadId: string,
  taskId?: string,
  cursor?: string,
): Promise<t.SubagentThreadView> {
  return request.get(endpoints.subagentThread(parentConversationId, threadId, taskId, cursor));
}

export function controlSubagentTask(
  parentConversationId: string,
  threadId: string,
  body: t.SubagentControlRequest,
): Promise<t.SubagentControlResponse> {
  return request.post(endpoints.subagentControl(parentConversationId, threadId), body);
}

export function getBackgroundTasks(conversationId: string): Promise<t.BackgroundTaskIndex> {
  return request.get(endpoints.backgroundTasks(conversationId));
}

export function cancelBackgroundTasks(
  conversationId: string,
  body: t.BackgroundTaskCancelRequest,
): Promise<t.BackgroundTaskCancelResponse> {
  return request.post(endpoints.backgroundTasksCancel(conversationId), body);
}

export function getPrompt(id: string): Promise<{ prompt: t.TPrompt }> {
  return request.get(endpoints.getPrompt(id));
}

export function getPrompts(filter: t.TPromptsWithFilterRequest): Promise<t.TPrompt[]> {
  return request.get(endpoints.getPromptsWithFilters(filter));
}

export function getAllPromptGroups(): Promise<q.AllPromptGroupsResponse> {
  return request.get(endpoints.getAllPromptGroups());
}

export function getPromptGroups(
  filter: t.TPromptGroupsWithFilterRequest,
): Promise<t.PromptGroupListResponse> {
  return request.get(endpoints.getPromptGroupsWithFilters(filter));
}

export function getPromptGroup(id: string): Promise<t.TPromptGroup> {
  return request.get(endpoints.getPromptGroup(id));
}

export function createPrompt(payload: t.TCreatePrompt): Promise<t.TCreatePromptResponse> {
  return request.post(endpoints.postPrompt(), payload);
}

export function addPromptToGroup(
  groupId: string,
  payload: t.TCreatePrompt,
): Promise<t.TCreatePromptResponse> {
  return request.post(endpoints.addPromptToGroup(groupId), payload);
}

export function updatePromptGroup(
  variables: t.TUpdatePromptGroupVariables,
): Promise<t.TUpdatePromptGroupResponse> {
  return request.patch(endpoints.updatePromptGroup(variables.id), variables.payload);
}

export function recordPromptGroupUsage(groupId: string): Promise<{ numberOfGenerations: number }> {
  return request.post(endpoints.recordPromptGroupUsage(groupId));
}

export function deletePrompt(payload: t.TDeletePromptVariables): Promise<t.TDeletePromptResponse> {
  return request.delete(endpoints.deletePrompt(payload));
}

export function makePromptProduction(id: string): Promise<t.TMakePromptProductionResponse> {
  return request.patch(endpoints.updatePromptTag(id));
}

export function updatePromptLabels(
  variables: t.TUpdatePromptLabelsRequest,
): Promise<t.TUpdatePromptLabelsResponse> {
  return request.patch(endpoints.updatePromptLabels(variables.id), variables.payload);
}

export function deletePromptGroup(id: string): Promise<t.TDeletePromptGroupResponse> {
  return request.delete(endpoints.deletePromptGroup(id));
}

export function getCategories(): Promise<t.TGetCategoriesResponse> {
  return request.get(endpoints.getCategories());
}

export function getRandomPrompts(
  variables: t.TGetRandomPromptsRequest,
): Promise<t.TGetRandomPromptsResponse> {
  return request.get(endpoints.getRandomPrompts(variables.limit, variables.skip));
}

/* Skills */

export function listSkills(params?: sk.TSkillListRequest): Promise<sk.TSkillListResponse> {
  const { search, cursor, limit, category } = params ?? {};
  return request.get(endpoints.listSkillsWithFilters({ q: search, after: cursor, limit, category }));
}

export function getSchedules(): Promise<sch.TSchedulesResponse> {
  return request.get(endpoints.schedules());
}

export async function enqueueAgentQueuedTurn(
  payload: qt.TEnqueueAgentQueuedTurnRequest,
): Promise<qt.TEnqueueAgentQueuedTurnResponse> {
  if (payload.codeApprovalMode == null) {
    return request.post(endpoints.agentQueuedTurns(), payload);
  }
  const unsupported = () =>
    Object.assign(new Error('Queued approval snapshots require protocol v2'), {
      response: { status: 409, data: { code: 'QUEUED_TURN_PROTOCOL_REQUIRED' } },
    });
  try {
    // The versioned URL is the capability gate. Do not preflight with a list:
    // retries must reach receipt lookup even when mutable access has changed.
    return await request.post(endpoints.agentQueuedTurns(2), payload);
  } catch (error) {
    const response = (error as { response?: { status?: number; data?: { code?: unknown } } })
      ?.response;
    const status = response?.status;
    // Structured origin responses (notably priority fallback) are authoritative.
    if ((status === 404 || status === 501) && typeof response?.data?.code !== 'string') {
      throw unsupported();
    }
    throw error;
  }
}

export function listAgentQueuedTurns(
  conversationId: string,
  clientRequestIds?: string[],
): Promise<qt.TListAgentQueuedTurnsResponse> {
  return request.get(endpoints.agentQueuedTurnsByConversation(conversationId, clientRequestIds));
}

export function cancelAgentQueuedTurn(
  queuedTurnId: string,
): Promise<qt.TCancelAgentQueuedTurnResponse> {
  return request.delete(endpoints.agentQueuedTurn(queuedTurnId));
}

export function getSchedule(id: string): Promise<sch.TSchedule> {
  return request.get(endpoints.schedule(id));
}

export function createSchedule(payload: sch.TCreateSchedule): Promise<sch.TSchedule> {
  return request.post(endpoints.schedules(), payload);
}

export function updateSchedule(id: string, payload: sch.TUpdateSchedule): Promise<sch.TSchedule> {
  return request.patch(endpoints.schedule(id), payload);
}

export function deleteSchedule(id: string): Promise<{ id: string }> {
  return request.delete(endpoints.schedule(id));
}

export function runScheduleNow(id: string): Promise<sch.TScheduleRunNowResponse> {
  return request.post(endpoints.runSchedule(id), {});
}

export function getSkill(id: string): Promise<sk.TSkill> {
  return request.get(endpoints.getSkill(id));
}

export function createSkill(payload: sk.TCreateSkill): Promise<sk.TSkill> {
  return request.post(endpoints.skills(), payload);
}

export function updateSkill(variables: sk.TUpdateSkillVariables): Promise<sk.TUpdateSkillResponse> {
  return request.patch(endpoints.getSkill(variables.id), {
    expectedVersion: variables.expectedVersion,
    ...variables.payload,
  });
}

export function deleteSkill(id: string): Promise<sk.TDeleteSkillResponse> {
  return request.delete(endpoints.getSkill(id));
}

type NativeSkillFile = {
  id: string;
  relativePath: string;
  name: string;
  mimeType: string;
  bytes: number;
  author: string;
  createdAt: string;
  updatedAt: string;
  skillVersion: number;
  order: number;
};

function projectSkillFile(skillId: string, file: NativeSkillFile): sk.TSkillFile {
  const prefix = file.relativePath.split('/')[0];
  const category = prefix === 'scripts' ? 'script' : prefix === 'references' ? 'reference' :
    prefix === 'assets' ? 'asset' : 'other';
  return {
    _id: file.id, file_id: file.id, skillId,
    relativePath: file.relativePath, filename: file.name,
    filepath: endpoints.skillFile(skillId, file.relativePath) + '?raw=true',
    source: f.FileSources.local, category, isExecutable: false,
    mimeType: file.mimeType, bytes: file.bytes, author: file.author,
    createdAt: file.createdAt, updatedAt: file.updatedAt,
    skillVersion: file.skillVersion, order: file.order,
  };
}

export async function listSkillFiles(skillId: string): Promise<sk.TListSkillFilesResponse> {
  const result = await request.get<{files: Array<NativeSkillFile | Pick<sk.TSkillFile, 'relativePath' | 'filename'>>}>(endpoints.skillFiles(skillId));
  return { files: result.files.map(file => 'id' in file ? projectSkillFile(skillId, file) : file) };
}

/** The editor must supply the version of the file it actually displayed.
 * Never refresh a stale version automatically before overwriting. */
export async function uploadSkillFile(skillId: string, formData: FormData): Promise<sk.TSkillFile> {
  const path = formData.get('relativePath');
  const version = formData.get('expectedVersion');
  const order = formData.get('order');
  const file = formData.get('file');
  if (typeof path !== 'string' || !path || typeof version !== 'string' ||
      !/^[1-9][0-9]*$/.test(version) || !Number.isSafeInteger(Number(version)) ||
      typeof order !== 'string' || !/^[0-9]+$/.test(order) ||
      !Number.isSafeInteger(Number(order)) ||
      !(file instanceof File) || formData.getAll('file').length !== 1 ||
      !formData.get('expectedFileId')) {
    throw new Error('A viewed native Skill revision and file identity are required');
  }
  const base64 = await skillFileBase64(file);
  const updated: NativeSkillFile = await request.put(endpoints.skillFile(skillId, path), {
    expectedVersion: Number(version), order: Number(order), base64,
    mimeType: file.type || 'application/octet-stream',
  });
  return projectSkillFile(skillId, updated);
}

async function skillFileBase64(file: File): Promise<string> {
  if (file.size > 10 * 1024 * 1024) throw new Error('Skill file exceeds 10 MiB');
  const bytes = new Uint8Array(await file.arrayBuffer());
  const chunks: string[] = [];
  for (let start = 0; start < bytes.length; start += 8192) {
    chunks.push(String.fromCharCode(...Array.from(bytes.subarray(start, start + 8192))));
  }
  return btoa(chunks.join(''));
}

/**
 * Import a skill from a .md, .zip, or .skill file. The backend extracts the
 * archive, creates the skill from SKILL.md, and persists all additional files.
 * Single HTTP request — no client-side zip processing needed.
 */
export async function importSkill(formData: FormData): Promise<sk.TSkill> {
  const file = formData.get('file');
  if (!(file instanceof File) || formData.getAll('file').length !== 1 ||
      file.size === 0 || file.size > 10 * 1024 * 1024) {
    throw new Error('Exactly one non-empty Skill bundle up to 10 MiB is required');
  }
  return request.post(endpoints.importSkill(), { filename: file.name, base64: await skillFileBase64(file) });
}

export async function getSkillFileContent(
  skillId: string,
  relativePath: string,
): Promise<sk.TSkillFileContentResponse> {
  const result = await request.get<sk.TSkillFileContentResponse & {id?: string}>(
    endpoints.skillFile(skillId, relativePath),
  );
  return { ...result, fileId: result.id, isBinary: result.isBinary === true };
}

export async function getSkillFileBlob(skillId: string, relativePath: string, signal?: AbortSignal): Promise<Blob> {
  const response = await request.getResponse<Blob>(
    endpoints.skillFile(skillId, relativePath) + '?raw=true', { responseType: 'blob', signal },
  );
  return response.data;
}

export function deleteSkillFile(
  skillId: string,
  relativePath: string,
): Promise<sk.TDeleteSkillFileResponse> {
  return request.delete(endpoints.skillFile(skillId, relativePath));
}

/* Skill Tree — persisted folders and editable files in LSM SQLite. */

export const getSkillTree = (skillId: string): Promise<t.TSkillTreeResponse> =>
  request.get(endpoints.skillTree({ skillId }));

export const createSkillNode = (
  skillId: string,
  data: FormData | t.TCreateSkillNodeRequest,
): Promise<t.TSkillNode> =>
  data instanceof FormData
    ? request.postMultiPart(endpoints.skillTree({ skillId }), data)
    : request.post(endpoints.skillTree({ skillId }), data);

export const updateSkillNode = (variables: {
  skillId: string;
  nodeId: string;
  data: t.TUpdateSkillNodeRequest;
}): Promise<t.TSkillNode> =>
  request.patch(
    endpoints.skillTree({ skillId: variables.skillId, path: variables.nodeId }),
    variables.data,
  );

export const deleteSkillNode = (variables: { skillId: string; nodeId: string }): Promise<void> =>
  request.delete(endpoints.skillTree({ skillId: variables.skillId, path: variables.nodeId }));

export const getSkillNodeContent = (variables: {
  skillId: string;
  nodeId: string;
}): Promise<{ content: string; mimeType: string }> =>
  request.get(
    endpoints.skillTree({
      skillId: variables.skillId,
      path: `${encodeURIComponent(variables.nodeId)}/content`,
    }),
  );

export const updateSkillNodeContent = (variables: {
  skillId: string;
  nodeId: string;
  content: string;
}): Promise<t.TSkillNode> =>
  request.put(
    endpoints.skillTree({
      skillId: variables.skillId,
      path: `${encodeURIComponent(variables.nodeId)}/content`,
    }),
    { content: variables.content },
  );

export function getGitHubSkillSyncStatus(): Promise<sk.TGitHubSkillSyncStatusResponse> {
  return request.get(endpoints.adminSkillsSyncStatus());
}

export function runGitHubSkillSync(): Promise<sk.TGitHubSkillSyncManualRunResponse> {
  return request.post(endpoints.adminSkillsSyncRun());
}

export function setGitHubSkillSyncCredential(variables: {
  credentialKey: string;
  token: string;
}): Promise<sk.TGitHubSkillSyncCredentialSummary> {
  return request.put(endpoints.adminSkillsSyncCredential(variables.credentialKey), {
    token: variables.token,
  } satisfies sk.TGitHubSkillSyncCredentialUpdateRequest);
}

export function deleteGitHubSkillSyncCredential(
  credentialKey: string,
): Promise<{ credentialKey: string; deleted: boolean }> {
  return request.delete(endpoints.adminSkillsSyncCredential(credentialKey));
}

/* Roles */
export function listRoles(): Promise<q.ListRolesResponse> {
  return request.get(`${endpoints.adminRoles()}?limit=200`);
}

export function getRole(roleName: string): Promise<r.TRole> {
  return request.get(endpoints.getRole(roleName));
}

export function updatePromptPermissions(
  variables: m.UpdatePromptPermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(endpoints.updatePromptPermissions(variables.roleName), variables.updates);
}

export function updateAgentPermissions(
  variables: m.UpdateAgentPermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(endpoints.updateAgentPermissions(variables.roleName), variables.updates);
}

export function updateMemoryPermissions(
  variables: m.UpdateMemoryPermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(endpoints.updateMemoryPermissions(variables.roleName), variables.updates);
}

export function updatePeoplePickerPermissions(
  variables: m.UpdatePeoplePickerPermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(
    endpoints.updatePeoplePickerPermissions(variables.roleName),
    variables.updates,
  );
}

export function updateMCPServersPermissions(
  variables: m.UpdateMCPServersPermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(endpoints.updateMCPServersPermissions(variables.roleName), variables.updates);
}

export function updateRemoteAgentsPermissions(
  variables: m.UpdateRemoteAgentsPermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(
    endpoints.updateRemoteAgentsPermissions(variables.roleName),
    variables.updates,
  );
}

export function updateMarketplacePermissions(
  variables: m.UpdateMarketplacePermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(endpoints.updateMarketplacePermissions(variables.roleName), variables.updates);
}

export function updateSkillPermissions(
  variables: m.UpdateSkillPermVars,
): Promise<m.UpdatePermResponse> {
  return request.put(endpoints.updateSkillPermissions(variables.roleName), variables.updates);
}

/* Tags */
export function getConversationTags(): Promise<t.TConversationTagsResponse> {
  return request.get(endpoints.conversationTags());
}

export function createConversationTag(
  payload: t.TConversationTagRequest,
): Promise<t.TConversationTagResponse> {
  return request.post(endpoints.conversationTags(), payload);
}

export function updateConversationTag(
  tag: string,
  payload: t.TConversationTagRequest,
): Promise<t.TConversationTagResponse> {
  return request.put(endpoints.conversationTags(tag), payload);
}
export function deleteConversationTag(tag: string): Promise<t.TConversationTagResponse> {
  return request.delete(endpoints.conversationTags(tag));
}

export function addTagToConversation(
  conversationId: string,
  payload: t.TTagConversationRequest,
): Promise<t.TTagConversationResponse> {
  return request.put(endpoints.addTagToConversation(conversationId), payload);
}
export function rebuildConversationTags(): Promise<t.TConversationTagsResponse> {
  return request.post(endpoints.conversationTags('rebuild'));
}

export async function healthCheck(): Promise<string> {
  const result = await request.get<{ ok: boolean }>('/healthz');
  if (result?.ok !== true) throw new Error('WorkGate health check failed');
  return 'ok';
}

export function getUserTerms(): Promise<t.TUserTermsResponse> {
  return request.get(endpoints.userTerms());
}

export function acceptTerms(): Promise<t.TAcceptTermsResponse> {
  return request.post(endpoints.acceptUserTerms());
}

export function getBanner(): Promise<t.TBannerResponse> {
  // There is no upstream-style administrative banner configured by WorkGate.
  return Promise.resolve(null);
}

// 2FA
export function enableTwoFactor(payload?: t.TEnable2FARequest): Promise<t.TEnable2FAResponse> {
  return request.post(endpoints.enableTwoFactor(), payload);
}

export function verifyTwoFactor(payload: t.TVerify2FARequest): Promise<t.TVerify2FAResponse> {
  return request.post(endpoints.verifyTwoFactor(), payload);
}

export function confirmTwoFactor(payload: t.TVerify2FARequest): Promise<t.TVerify2FAResponse> {
  return request.post(endpoints.confirmTwoFactor(), payload);
}

export function disableTwoFactor(payload?: t.TDisable2FARequest): Promise<t.TDisable2FAResponse> {
  return request.post(endpoints.disableTwoFactor(), payload);
}

export function regenerateBackupCodes(
  payload?: t.TRegenerateBackupCodesRequest,
): Promise<t.TRegenerateBackupCodesResponse> {
  return request.post(endpoints.regenerateBackupCodes(), payload);
}

export function verifyTwoFactorTemp(
  payload: t.TVerify2FATempRequest,
): Promise<t.TVerify2FATempResponse> {
  return request.post(endpoints.verifyTwoFactorTemp(), payload);
}

/* Memories */
export const getMemories = (): Promise<q.MemoriesResponse> => {
  return request.get(endpoints.memories());
};

export const deleteMemory = (key: string, agentId?: string): Promise<q.DeleteMemoryResponse> => {
  return request.delete(endpoints.memory(key, agentId));
};

export const deleteMemoryById = (id: string, agentId?: string): Promise<q.DeleteMemoryResponse> => {
  return request.delete(endpoints.memoryById(id, agentId));
};

export const updateMemory = (
  key: string,
  value: string,
  originalKey?: string,
  agentId?: string,
): Promise<q.UpdateMemoryResponse> => {
  return request.patch(endpoints.memory(originalKey || key, agentId), {
    key,
    value,
  });
};

export const updateMemoryById = (
  id: string,
  value: string,
  key?: string,
  agentId?: string,
): Promise<q.UpdateMemoryResponse> => {
  return request.patch(endpoints.memoryById(id, agentId), {
    value,
    ...(key ? { key } : {}),
  });
};

export type NativeMemoryPreferences = { available: boolean; memories: boolean };

const memoryPreferencesUrl = (owner: string) =>
  `${endpoints.memoryPreferences()}?owner=${encodeURIComponent(owner)}`;

export const getMemoryPreferences = (owner: string): Promise<NativeMemoryPreferences> =>
  request.get(memoryPreferencesUrl(owner));

export const updateMemoryPreferences = (
  owner: string,
  preferences: { memories: boolean },
): Promise<NativeMemoryPreferences> => request.patch(memoryPreferencesUrl(owner), preferences);

export const createMemory = (data: {
  key: string;
  value: string;
  agentId?: string;
}): Promise<{ created: boolean; memory: q.TUserMemory }> => {
  return request.post(endpoints.memories(), data);
};

export function searchPrincipals(
  params: q.PrincipalSearchParams,
): Promise<q.PrincipalSearchResponse> {
  return request.get(endpoints.searchPrincipals(params));
}

export function getAccessRoles(
  resourceType: permissions.ResourceType,
): Promise<q.AccessRolesResponse> {
  return request.get(endpoints.getAccessRoles(resourceType));
}

export function getResourcePermissions(
  resourceType: permissions.ResourceType,
  resourceId: string,
): Promise<permissions.TGetResourcePermissionsResponse> {
  return request.get(endpoints.getResourcePermissions(resourceType, resourceId));
}

export function updateResourcePermissions(
  resourceType: permissions.ResourceType,
  resourceId: string,
  data: permissions.TUpdateResourcePermissionsRequest,
): Promise<permissions.TUpdateResourcePermissionsResponse> {
  return request.put(endpoints.updateResourcePermissions(resourceType, resourceId), data);
}

export async function getEffectivePermissions(
  resourceType: permissions.ResourceType,
  resourceId: string,
): Promise<permissions.TEffectivePermissionsResponse> {
  if (resourceType === permissions.ResourceType.REMOTE_AGENT) {
    // The native owner-only workspace has no remote Agent permission surface.
    return { permissionBits: 0 };
  }
  if (resourceType === permissions.ResourceType.AGENT) {
    const agent = await getAgentById({ agent_id: resourceId });
    if (agent.id !== resourceId || agent.isEditable !== true) {
      throw new Error('Native Agent identity or ownership mismatch');
    }
    return { permissionBits: permissions.PermissionBits.VIEW | permissions.PermissionBits.EDIT | permissions.PermissionBits.DELETE };
  }
  return request.get(endpoints.getEffectivePermissions(resourceType, resourceId));
}

export function getAllEffectivePermissions(
  resourceType: permissions.ResourceType,
): Promise<permissions.TAllEffectivePermissionsResponse> {
  return request.get(endpoints.getAllEffectivePermissions(resourceType));
}

// SharePoint Graph API Token
export function getGraphApiToken(params: q.GraphTokenParams): Promise<q.GraphTokenResponse> {
  return request.get(endpoints.graphToken(params.scopes));
}

export function getDomainServerBaseUrl(): string {
  return `${endpoints.apiBaseUrl()}/api`;
}

/* Active Jobs */
export interface ActiveJobsResponse {
  activeJobIds: string[];
}

export interface NativeStreamStatus {
  active: boolean;
  streamId?: string;
  userMessageId?: string;
  responseMessageId?: string;
  createdAt?: number;
  generationProtocolVersion?: number;
  status?: 'running' | 'complete' | 'error' | 'aborted' | 'requires_action' | 'interrupted';
}

export async function getConversationGeneration(id: string): Promise<NativeStreamStatus> {
  const result = await request.get<{
    generation: {
      runId: string;
      conversationId: string;
      userMessageId: string;
      responseMessageId: string;
      generationCreatedAt: number;
      generationProtocolVersion: number;
      status: NonNullable<NativeStreamStatus['status']>;
    } | null;
  }>(endpoints.conversationGeneration(id));
  const generation = result.generation;
  if (!generation) return {active: false};
  if (generation.conversationId !== id) throw new Error('Generation conversation identity mismatch');
  return {
    active: generation.status === 'running' || generation.status === 'requires_action',
    streamId: generation.runId,
    userMessageId: generation.userMessageId,
    responseMessageId: generation.responseMessageId,
    createdAt: generation.generationCreatedAt,
    generationProtocolVersion: generation.generationProtocolVersion,
    status: generation.status,
  };
}

export type LiveCompactionReceipt = { runId: string; requestId: string };

export function getActiveCompaction(
  conversationId: string,
): Promise<{ active: boolean; receipt?: LiveCompactionReceipt }> {
  return request.get(
    `${endpoints.liveCompaction()}?conversationId=${encodeURIComponent(conversationId)}`,
  );
}

export function requestLiveCompaction(
  conversationId: string,
  parentMessageId?: string | null,
  clientRequestId?: string,
): Promise<LiveCompactionReceipt> {
  return request.post(endpoints.liveCompaction(), {
    conversationId,
    parentMessageId,
    clientRequestId,
  });
}

export function getLiveCompactionStatus(receipt: LiveCompactionReceipt): Promise<{
  status: 'pending' | 'complete' | 'failed';
  responseMessageId?: string;
  generationCreatedAt?: number;
  responseMessage?: s.TMessage;
}> {
  return request.get(endpoints.liveCompactionStatus(receipt.runId, receipt.requestId));
}

export const getActiveJobs = (): Promise<ActiveJobsResponse> => {
  return request.get(endpoints.activeJobs());
};
