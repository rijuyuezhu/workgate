import * as service from '../src/data-service';
import request from '../src/request';
import { FileSources } from '../src/types/files';
import { EToolResources } from '../src/types/tools';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: {
    get: jest.fn(),
    getResponse: jest.fn(),
    postMultiPart: jest.fn(),
    deleteWithOptions: jest.fn(),
  },
}));

const root = '/api/ui/chat/files';
const record = { file_id: 'native-file', filename: '报告.txt', user: 'owner' };
function uploadForm() {
  const form = new FormData();
  form.append('file', new File(['hello'], encodeURIComponent('报告.txt'), { type: 'text/plain' }));
  form.append('file_id', 'temporary');
  form.append('endpoint', 'openAI');
  form.append('conversationId', 'not-a-server-file-binding');
  return form;
}

beforeEach(() => jest.clearAllMocks());

test('uploads only the native file and correlates the temporary draft id', async () => {
  (request.postMultiPart as jest.Mock).mockResolvedValue(record);
  const signal = new AbortController().signal;
  expect(await service.uploadFile(uploadForm(), signal, true)).toEqual({
    ...record,
    temp_file_id: 'temporary',
  });
  const [url, body, options] = (request.postMultiPart as jest.Mock).mock.calls[0];
  expect(url).toBe(root);
  expect(Array.from(body.keys())).toEqual(['file']);
  expect(body.get('file').name).toBe('报告.txt');
  expect(await body.get('file').text()).toBe('hello');
  expect(options).toEqual({ signal });
  await service.uploadImage(uploadForm());
  expect(request.postMultiPart).toHaveBeenLastCalledWith(root, expect.any(FormData), undefined);
});

test('selects native agent context only for explicit resource operations', async () => {
  (request.postMultiPart as jest.Mock).mockResolvedValue(record);
  const form = uploadForm();
  form.append('agent_id', 'agent/id');
  form.append('tool_resource', 'context');
  await service.uploadFile(form);
  expect(request.postMultiPart).toHaveBeenLastCalledWith(
    root + '/agent/agent%2Fid',
    expect.any(FormData),
    undefined,
  );
  form.append('message_file', 'true');
  await service.uploadFile(form);
  expect(request.postMultiPart).toHaveBeenLastCalledWith(root, expect.any(FormData), undefined);
  form.delete('message_file');
  form.set('tool_resource', 'file_search');
  await expect(service.uploadFile(form)).rejects.toThrow('Only native agent context');
  form.set('assistant_id', 'assistant');
  await expect(service.uploadFile(form)).rejects.toThrow('Assistant attachments');
});

test('uses authenticated native list, configuration and blob download', async () => {
  await service.getFiles();
  expect(request.get).toHaveBeenLastCalledWith(root);
  await service.getAgentFiles('agent/id');
  expect(request.get).toHaveBeenLastCalledWith(root + '/agent/agent%2Fid');
  await service.getFileConfig();
  expect(request.get).toHaveBeenLastCalledWith(root + '/config');
  await service.getFileDownload('ignored-owner', 'file/id');
  expect(request.getResponse).toHaveBeenCalledWith(
    root + '/download/file%2Fid',
    expect.objectContaining({ responseType: 'blob' }),
  );
  await expect(service.getFileDownloadURL('owner', 'id')).rejects.toThrow('authenticated blob');
  expect(await service.markFilesUsage({ file_ids: ['id'] })).toEqual({ held: 0 });
});

test('deletes by server-issued identities without forwarding paths and preserves partial failures', async () => {
  const files = ['a', 'b', 'a'].map((file_id) => ({
    file_id,
    filepath: '/not-forwarded',
    embedded: false,
    source: FileSources.local,
  }));
  (request.deleteWithOptions as jest.Mock)
    .mockResolvedValueOnce({ deletedFileIds: ['a'], failedFileIds: ['b'] })
    .mockResolvedValueOnce({ success: true });
  expect(await service.deleteFiles({ files })).toMatchObject({
    deletedFileIds: ['a'],
    failedFileIds: ['b'],
  });
  expect(request.deleteWithOptions).toHaveBeenLastCalledWith(root, {
    data: { file_ids: ['a', 'b'] },
  });
  expect(
    await service.deleteFiles({
      files,
      agent_id: 'agent/id',
      tool_resource: EToolResources.context,
    }),
  ).toMatchObject({ deletedFileIds: ['a', 'b'], failedFileIds: [] });
  expect(request.deleteWithOptions).toHaveBeenLastCalledWith(root + '/agent/agent%2Fid', {
    data: { file_ids: ['a', 'b'] },
  });
});
