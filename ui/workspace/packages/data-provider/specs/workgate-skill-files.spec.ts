import * as service from '../src/data-service';
import request from '../src/request';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn(), put: jest.fn(), getResponse: jest.fn() },
}));

const root = '/api/ui/chat/skills';
const record = {
  id: 'file-id',
  relativePath: 'references/报告.txt',
  name: '报告.txt',
  bytes: 5,
  mimeType: 'text/plain',
  skillVersion: 3,
  order: 7,
  author: 'owner',
  createdAt: '2026-01-01',
  updatedAt: '2026-01-01',
};
const nativeFileUrl = root + '/skill%2Fid/files/references%2F%E6%8A%A5%E5%91%8A.txt';
beforeEach(() => jest.clearAllMocks());

test('projects managed metadata but keeps installed inventory path-only', async () => {
  (request.get as jest.Mock)
    .mockResolvedValueOnce({ files: [record] })
    .mockResolvedValueOnce({ files: [{ relativePath: 'readme.txt', filename: 'readme.txt' }] });
  expect((await service.listSkillFiles('skill/id')).files[0]).toMatchObject({
    _id: record.id,
    file_id: record.id,
    filename: record.name,
    skillVersion: 3,
    order: 7,
    filepath: nativeFileUrl + '?raw=true',
    category: 'reference',
  });
  expect(request.get).toHaveBeenLastCalledWith(root + '/skill%2Fid/files');
  expect(await service.listSkillFiles('deployment:installed')).toEqual({
    files: [{ relativePath: 'readme.txt', filename: 'readme.txt' }],
  });
});

test('reads file revision and downloads through the native authenticated request', async () => {
  (request.get as jest.Mock).mockResolvedValue({
    ...record,
    filename: record.name,
    content: 'hello',
  });
  expect(await service.getSkillFileContent('skill/id', record.relativePath)).toMatchObject({
    fileId: record.id,
    skillVersion: 3,
    order: 7,
    isBinary: false,
    content: 'hello',
  });
  expect(request.get).toHaveBeenLastCalledWith(nativeFileUrl);
  const blob = new Blob(['hello']);
  (request.getResponse as jest.Mock).mockResolvedValue({ data: blob });
  const signal = new AbortController().signal;
  expect(await service.getSkillFileBlob('skill/id', record.relativePath, signal)).toBe(blob);
  expect(request.getResponse).toHaveBeenCalledWith(nativeFileUrl + '?raw=true', {
    responseType: 'blob',
    signal,
  });
});

test('uses the viewed revision, preserves order, and never refreshes a conflict', async () => {
  const form = new FormData();
  form.append('file', new File(['next'], record.name, { type: 'text/plain' }));
  form.append('relativePath', record.relativePath);
  form.append('expectedFileId', record.id);
  form.append('order', '7');
  await expect(service.uploadSkillFile('skill/id', form)).rejects.toThrow(
    'viewed native Skill revision',
  );
  expect(request.put).not.toHaveBeenCalled();
  form.append('expectedVersion', '3');
  (request.put as jest.Mock)
    .mockResolvedValueOnce({ ...record, skillVersion: 4 })
    .mockRejectedValueOnce({ response: { status: 409 } });
  expect(await service.uploadSkillFile('skill/id', form)).toMatchObject({
    file_id: record.id,
    skillVersion: 4,
    order: 7,
  });
  expect(request.put).toHaveBeenLastCalledWith(nativeFileUrl, {
    expectedVersion: 3,
    order: 7,
    base64: 'bmV4dA==',
    mimeType: 'text/plain',
  });
  await expect(service.uploadSkillFile('skill/id', form)).rejects.toMatchObject({
    response: { status: 409 },
  });
  expect(request.get).not.toHaveBeenCalled();
});
