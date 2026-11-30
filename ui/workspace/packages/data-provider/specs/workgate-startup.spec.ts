import * as service from '../src/data-service';
import request from '../src/request';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn() },
}));

const profiles = [
  {
    provider: 'openai',
    configured: true,
    models: ['gpt-4.1'],
    model_contexts: { 'gpt-4.1': 100000 },
  },
  { provider: 'anthropic', configured: false, models: ['claude'] },
  {
    provider: 'openai-responses',
    name: 'Lab Channel',
    configured: true,
    models: ['model-a', 'model-b'],
    model_contexts: { 'model-a': 4096, 'model-b': 0, hidden: 99 },
  },
  { provider: 'google', configured: true, models: [] },
];

describe('native startup and model discovery', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    (request.get as jest.Mock).mockResolvedValue({ providers: profiles });
  });

  it('uses a native-only startup config, not a second login system', async () => {
    const config = await service.getStartupConfig();
    expect(config.appTitle).toBe('Workgate');
    expect(config.emailLoginEnabled).toBe(false);
    expect(config.registrationEnabled).toBe(false);
    expect(config.sharedLinksEnabled).toBe(false);
    expect(config.interface?.presets).toBe(false);
    expect(config.interface?.modelSelect).toBe(true);
    expect(request.get).not.toHaveBeenCalled();
  });

  it('does not request unconfigured remote speech or banner services', async () => {
    expect(await service.getBanner()).toBeNull();
    expect(await service.getCustomConfigSpeech()).toEqual({
      message: 'not_found',
      sttExternal: '',
      ttsExternal: '',
    });
    expect(request.get).not.toHaveBeenCalled();
  });

  it('checks actual native process health without a workspace-relative request', async () => {
    (request.get as jest.Mock).mockResolvedValueOnce({ ok: true });
    expect(await service.healthCheck()).toBe('ok');
    expect(request.get).toHaveBeenCalledWith('/healthz');
    (request.get as jest.Mock).mockResolvedValueOnce({ ok: false });
    await expect(service.healthCheck()).rejects.toThrow('health check failed');
  });

  it('projects only configured channels and preserves exact named-channel identity', async () => {
    expect(await service.getModels()).toEqual({
      openAI: ['gpt-4.1'],
      'Lab Channel': ['model-a', 'model-b'],
    });
    expect(await service.getAIEndpoints()).toEqual({
      openAI: {
        order: 0,
        name: 'openAI',
        type: 'openAI',
        userProvide: false,
        userProvideURL: false,
        disableBuilder: true,
      },
      'Lab Channel': {
        order: 1,
        name: 'Lab Channel',
        type: 'custom',
        userProvide: false,
        userProvideURL: false,
        disableBuilder: true,
      },
      agents: { order: 2, name: 'agents', type: 'agents', disableBuilder: false, capabilities: [] },
    });
    expect(await service.getTokenConfig()).toEqual({
      openAI: { 'gpt-4.1': { context: 100000 } },
      'Lab Channel': { 'model-a': { context: 4096 } },
    });
    expect(request.get).toHaveBeenCalledTimes(3);
    expect(request.get).toHaveBeenLastCalledWith('/api/ui/chat/providers');
  });

  it('does not manufacture a model or mask a discovery failure', async () => {
    (request.get as jest.Mock).mockResolvedValueOnce({ providers: [] });
    expect(await service.getModels()).toEqual({});
    (request.get as jest.Mock).mockRejectedValueOnce(new Error('unavailable'));
    await expect(service.getAIEndpoints()).rejects.toThrow('unavailable');
  });
});
