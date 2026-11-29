import * as service from '../src/data-service';
import request from '../src/request';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn(), post: jest.fn(), patch: jest.fn(), delete: jest.fn() },
}));

const root = '/api/ui/chat/skills';
beforeEach(() => jest.clearAllMocks());

test('translates native catalog search, category and cursor without changing identity', async () => {
  const response = {
    skills: [{ _id: 'deployment:installed', source: 'deployment' }],
    after: '12',
    has_more: true,
  };
  (request.get as jest.Mock).mockResolvedValue(response);
  expect(
    await service.listSkills({
      search: 'review + tests',
      category: 'Research',
      cursor: '10',
      limit: 2,
    }),
  ).toEqual(response);
  const url = new URL((request.get as jest.Mock).mock.calls[0][0], 'https://workgate.example');
  expect(url.pathname).toBe(root);
  expect(Object.fromEntries(url.searchParams)).toEqual({
    q: 'review + tests',
    after: '10',
    category: 'Research',
    limit: '2',
  });
  await service.getSkill('deployment:installed');
  expect(request.get).toHaveBeenLastCalledWith(root + '/deployment%3Ainstalled');
});

test('uses native Skill version fence and explicit owner-state replacement', async () => {
  const body = { name: 'review', description: 'Review', body: '# Review' };
  await service.createSkill(body);
  expect(request.post).toHaveBeenLastCalledWith(root, body);
  await service.updateSkill({ id: 'skill/id', expectedVersion: 3, payload: { body: 'new' } });
  expect(request.patch).toHaveBeenLastCalledWith(root + '/skill%2Fid', {
    expectedVersion: 3,
    body: 'new',
  });
  await service.deleteSkill('skill/id');
  expect(request.delete).toHaveBeenLastCalledWith(root + '/skill%2Fid');
  await service.getSkillStates();
  expect(request.get).toHaveBeenLastCalledWith(root + '/states');
  await service.updateSkillStates({ 'deployment:installed': false });
  expect(request.post).toHaveBeenLastCalledWith(root + '/states', {
    skillStates: { 'deployment:installed': false },
  });
});

test('imports exact bytes into the native bundle API and refuses invalid file cardinality', async () => {
  const form = new FormData();
  const bytes = Uint8Array.of(0, 128, 255, 42);
  form.append('file', new File([bytes], 'bundle.skill'));
  await service.importSkill(form);
  expect(request.post).toHaveBeenCalledWith(root + '/import', {
    filename: 'bundle.skill',
    base64: 'AID/Kg==',
  });
  form.append('file', new File(['extra'], 'extra.md'));
  await expect(service.importSkill(form)).rejects.toThrow('Exactly one');
  await expect(service.importSkill(new FormData())).rejects.toThrow('Exactly one');
  expect(request.post).toHaveBeenCalledTimes(1);
});
