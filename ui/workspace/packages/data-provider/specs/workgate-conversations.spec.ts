import * as endpoints from '../src/api-endpoints';
import * as service from '../src/data-service';
import request from '../src/request';
import { Constants } from '../src/config';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn(), patch: jest.fn(), delete: jest.fn() },
}));

const root = '/api/ui/chat/conversations';

describe('native conversation API', () => {
  beforeEach(() => jest.clearAllMocks());

  it('translates archive and bookmark filters, preserves the cursor and sort', async () => {
    const params = {
      isArchived: true,
      tags: ['a/b', 'space here'],
      sortBy: 'title' as const,
      sortDirection: 'asc' as const,
      cursor: 'cursor+',
      projectId: 'p',
      limit: 3,
    };
    const url = new URL(endpoints.conversations(params), 'https://workgate.example');
    expect(url.pathname).toBe(root);
    expect(url.searchParams.get('archived')).toBe('true');
    expect(url.searchParams.getAll('tag')).toEqual(params.tags);
    expect(url.searchParams.get('sortBy')).toBe('title');
    expect(url.searchParams.get('sortDirection')).toBe('asc');
    expect(url.searchParams.get('cursor')).toBe('cursor+');
    expect(url.searchParams.get('projectId')).toBe('p');
    expect(url.searchParams.get('limit')).toBe('3');
    expect(url.searchParams.has('isArchived')).toBe(false);
    expect(url.searchParams.has('tags')).toBe(false);
    await service.listConversations(params);
    expect(request.get).toHaveBeenCalledWith(endpoints.conversations(params));
  });

  it('uses the protected resource for read and metadata writes', async () => {
    const id = 'chat/id';
    const url = root + '/chat%2Fid';
    await service.getConversationById(id);
    expect(request.get).toHaveBeenCalledWith(url);
    await service.updateConversation({ conversationId: id, title: 'Renamed', chatProjectId: null });
    expect(request.patch).toHaveBeenLastCalledWith(url, { title: 'Renamed', projectId: null });
    await service.archiveConversation({ conversationId: id, isArchived: true });
    expect(request.patch).toHaveBeenLastCalledWith(url, { isArchived: true });
    await service.pinConversation({ conversationId: id, pinned: false });
    expect(request.patch).toHaveBeenLastCalledWith(url, { pinned: false });
    await service.deleteConversation({ conversationId: id });
    expect(request.delete).toHaveBeenCalledWith(url);
    expect(() => service.deleteConversation({})).toThrow('conversationId');
  });

  it('saves native model selection without provider display fields', async () => {
    await service.updateConversation({
      conversationId: 'id',
      model: '',
      endpoint: 'openAI',
      endpointType: 'openAI',
      agent_id: null,
      spec: null,
      assistant_id: null,
      iconURL: null,
      modelLabel: null,
    } as unknown as Parameters<typeof service.updateConversation>[0]);
    expect(request.patch).toHaveBeenCalledWith(root + '/id', {
      model: null,
      endpoint: 'openAI',
      agent_id: null,
    });
    expect(() =>
      service.updateConversation({
        conversationId: 'id',
        assistant_id: 'foreign-assistant',
      } as Parameters<typeof service.updateConversation>[0]),
    ).toThrow('not supported');
  });

  it('drains message pages in chronological order and preserves branch parents', async () => {
    const user = { messageId: 'u', parentMessageId: null, role: 'user', text: 'prompt' };
    const assistant = { messageId: 'a', parentMessageId: 'u', role: 'assistant', text: 'reply' };
    const branch = { messageId: 'b', parentMessageId: 'u', role: 'assistant', text: 'branch' };
    (request.get as jest.Mock)
      .mockResolvedValueOnce({ messages: [assistant, branch], nextCursor: 'older+' })
      .mockResolvedValueOnce({ messages: [user], nextCursor: null });
    expect(await service.getMessagesByConvoId('id')).toEqual([
      { ...user, parentMessageId: Constants.NO_PARENT, isCreatedByUser: true },
      { ...assistant, isCreatedByUser: false },
      { ...branch, isCreatedByUser: false },
    ]);
    expect(request.get).toHaveBeenNthCalledWith(1, root + '/id/messages?limit=200');
    expect(request.get).toHaveBeenNthCalledWith(2, root + '/id/messages?limit=200&cursor=older%2B');
    (request.get as jest.Mock).mockResolvedValueOnce(assistant);
    expect(await service.getMessageById('id', 'a/b')).toEqual([
      { ...assistant, isCreatedByUser: false },
    ]);
    expect(request.get).toHaveBeenLastCalledWith(root + '/id/messages/a%2Fb');
  });

  it('does not query unsaved chats or loop on a repeated cursor', async () => {
    expect(await service.getMessagesByConvoId(Constants.NEW_CONVO)).toEqual([]);
    expect(await service.getMessagesByConvoId(Constants.PENDING_CONVO)).toEqual([]);
    expect(request.get).not.toHaveBeenCalled();
    (request.get as jest.Mock).mockResolvedValue({ messages: [], nextCursor: 'same' });
    await expect(service.getMessagesByConvoId('id')).rejects.toThrow(
      'Repeated conversation history cursor',
    );
    expect(request.get).toHaveBeenCalledTimes(2);
  });
});
