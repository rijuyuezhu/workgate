import * as service from '../src/data-service';
import request from '../src/request';
import { Constants } from '../src/config';

jest.mock('../src/request', () => ({ __esModule: true, default: { get: jest.fn() } }));

test('searches native owner-scoped messages, preserving pagination and message display metadata', async () => {
  (request.get as jest.Mock).mockResolvedValue({
    messages: [
      {
        messageId: 'm',
        conversationId: 'c',
        parentMessageId: null,
        role: 'user',
        title: 'Title',
        text: 'Search',
      },
    ],
    nextCursor: 'more+',
  });
  expect(await service.getSearchEnabled()).toBe(true);
  expect(await service.listMessages({ search: 'a+b', cursor: 'cursor+', pageSize: 5 })).toEqual({
    messages: [
      {
        messageId: 'm',
        conversationId: 'c',
        parentMessageId: Constants.NO_PARENT,
        isCreatedByUser: true,
        role: 'user',
        title: 'Title',
        text: 'Search',
      },
    ],
    nextCursor: 'more+',
  });
  expect(request.get).toHaveBeenCalledWith(
    '/api/ui/chat/messages/search?search=a%2Bb&cursor=cursor%2B&limit=5',
  );
});
