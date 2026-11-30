import * as service from '../src/data-service';
import request from '../src/request';

jest.mock('../src/request', () => ({
  __esModule: true,
  default: { get: jest.fn(), patch: jest.fn() },
}));

const url = '/api/ui/chat/preferences?owner=alice%2Fteam';
const favorites = [{ model: 'm', endpoint: 'channel' }];
const pinnedOrder = ['favorite:model:m', 'chat:id'];

describe('native favorites', () => {
  beforeEach(() => jest.clearAllMocks());

  it('reads the account-scoped preference record and defaults missing values', async () => {
    (request.get as jest.Mock).mockResolvedValueOnce({}).mockResolvedValueOnce({ favorites, pinnedOrder }).mockResolvedValueOnce({ favorites, pinnedOrder });
    expect(await service.getFavorites('alice/team')).toEqual([]);
    expect(await service.getFavorites('alice/team')).toEqual(favorites);
    expect(await service.getPinnedOrder('alice/team')).toEqual(pinnedOrder);
    expect(request.get).toHaveBeenLastCalledWith(url);
  });

  it('patches only the intended preference with the original owner guard', async () => {
    (request.patch as jest.Mock).mockResolvedValue({ favorites, pinnedOrder, theme: 'dark' });
    expect(await service.updateFavorites(favorites, 'alice/team')).toEqual(favorites);
    expect(request.patch).toHaveBeenLastCalledWith(url, { favorites });
    expect(await service.updatePinnedOrder(pinnedOrder, 'alice/team')).toEqual(pinnedOrder);
    expect(request.patch).toHaveBeenLastCalledWith(url, { pinnedOrder });
  });

  it('does not issue account requests without a verified owner', async () => {
    await expect(service.getFavorites(undefined)).rejects.toThrow('session unavailable');
    await expect(service.updatePinnedOrder(pinnedOrder, undefined)).rejects.toThrow('session unavailable');
    expect(request.get).not.toHaveBeenCalled();
    expect(request.patch).not.toHaveBeenCalled();
  });
});
