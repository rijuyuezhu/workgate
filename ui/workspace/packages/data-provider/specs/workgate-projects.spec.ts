import * as endpoints from '../src/api-endpoints';
import * as service from '../src/data-service';
import request from '../src/request';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn(), post: jest.fn(), patch: jest.fn(), delete: jest.fn(), put: jest.fn() },
}));

const root = '/api/ui/chat/projects';

describe('native project API', () => {
  beforeEach(() => jest.clearAllMocks());

  it('preserves project search, sorting and pagination on native routes', async () => {
    const params = {
      search: 'a+b',
      sortBy: 'lastConversationAt' as const,
      sortDirection: 'desc' as const,
      cursor: 'cursor+',
      limit: 10,
    };
    const url = new URL(endpoints.projects(params), 'https://workgate.example');
    expect(url.pathname).toBe(root);
    expect(Object.fromEntries(url.searchParams)).toEqual({
      search: 'a+b',
      sortBy: 'lastConversationAt',
      sortDirection: 'desc',
      cursor: 'cursor+',
      limit: '10',
    });
    await service.listProjects(params);
    expect(request.get).toHaveBeenCalledWith(endpoints.projects(params));
  });

  it('uses native CRUD and assignment routes with encoded resource identifiers', async () => {
    const id = 'project/id';
    const url = root + '/project%2Fid';
    await service.getProjectById(id);
    expect(request.get).toHaveBeenCalledWith(url);
    await service.createProject({ name: 'Research', description: 'Notes' });
    expect(request.post).toHaveBeenCalledWith(root, { name: 'Research', description: 'Notes' });
    await service.updateProject({ projectId: id, name: 'Renamed' });
    expect(request.patch).toHaveBeenCalledWith(url, { name: 'Renamed' });
    await service.deleteProject(id);
    expect(request.delete).toHaveBeenCalledWith(url);
    await service.assignConversationToProject({ conversationId: 'chat/id', projectId: id });
    expect(request.put).toHaveBeenCalledWith(root + '/conversations/chat%2Fid', { projectId: id });
    await service.assignConversationToProject({ conversationId: 'chat/id', projectId: null });
    expect(request.put).toHaveBeenLastCalledWith(root + '/conversations/chat%2Fid', {
      projectId: null,
    });
  });
});
