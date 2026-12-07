import { afterEach, beforeEach, expect, it, vi } from 'vitest';
const mocks = vi.hoisted(() => ({ token: vi.fn(), storeToken: vi.fn(), publish: vi.fn(), signOut: vi.fn(), trackJob: vi.fn() }));
vi.mock('./authClient', () => ({ getAccessToken: mocks.token, signOut: mocks.signOut }));
vi.mock('./jobTracker', () => ({ trackJob: mocks.trackJob }));
vi.mock('./passwordAuthClient', () => ({ setSessionToken: mocks.storeToken }));
vi.mock('./libraryChanges', () => ({ publishLibraryChange: mocks.publish }));
vi.mock('./apiClient', async () => {
    const { resolveServiceUrl } = await import('./apiOwnership');
    return { resolveApiUrl: (path: string, method: string) => resolveServiceUrl(path, method, 'https://core', 'https://archive') };
});
import * as library from './libraryClient';

const fetchMock = vi.fn();
beforeEach(() => {
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockReset().mockResolvedValue({ ok: true, json: async () => ({ token: 'replacement', activeLibraryId: 'lib', status: 'queued', jobId: 'job' }) });
    mocks.token.mockReset().mockResolvedValue('session');
    mocks.storeToken.mockReset();
    mocks.publish.mockReset();
    mocks.signOut.mockReset();
    mocks.trackJob.mockReset();
});
afterEach(() => vi.unstubAllGlobals());

it('routes all management actions to core and retains authentication headers', async () => {
    await library.getMine();
    await library.getMembers();
    await library.sendInvite('friend@example.com', 'join');
    await library.revokePendingInvite('invite');
    await library.getInviteInfo('token');
    await library.acceptInvite('token');
    await library.switchLibrary('lib');
    await library.renameLibrary('Family');
    await library.removeMember('member');
    await library.leaveLibrary('lib');
    expect(fetchMock).toHaveBeenCalledTimes(10);
    for (const [url, init] of fetchMock.mock.calls) {
        expect(url).toMatch(/^https:\/\/core\/api\/library\//);
        expect(init.headers.Authorization).toBe('Bearer session');
    }
    expect(mocks.storeToken).toHaveBeenCalledTimes(3);
    expect(mocks.storeToken).toHaveBeenLastCalledWith('replacement');
});

it('routes deletion, cleanup and both download mechanisms to archive', async () => {
    await library.deleteLibrary();
    await library.requestLibraryClean('proof');
    await library.confirmLibraryClean('token');
    await library.getLibraryCleanStatus('job');
    await library.getLibraryCleanConfirmationStatus('token');
    await library.getLibraryCleanupInfo();
    await library.requestLibraryDownload();
    await library.getLibraryDownloadStatus('job');
    await library.getLibraryExportManifestPage('cursor');
    expect(fetchMock).toHaveBeenCalledTimes(9);
    for (const [url] of fetchMock.mock.calls) expect(url).toMatch(/^https:\/\/archive\/api\/library/);
    expect(fetchMock.mock.calls[0][1].method).toBe('DELETE');
    expect(mocks.publish).toHaveBeenCalledWith('library-cleanup', expect.any(Array), expect.objectContaining({ jobId: 'job', notifyCurrentTab: true }));
});

it('follows delete library as a job and signs out three seconds after it is done', async () => {
    vi.useFakeTimers();
    try {
        expect(await library.deleteLibrary()).toBe('job');
        expect(mocks.signOut).not.toHaveBeenCalled(); // the account is still there while the job runs
        const [jobId, options] = mocks.trackJob.mock.calls[0];
        expect(jobId).toBe('job');
        expect(options).toMatchObject({ label: 'Deleting your library…', notify: true });
        options.onSettled({ status: 'done' });
        vi.advanceTimersByTime(library.DELETE_SIGN_OUT_DELAY_MS - 1);
        expect(mocks.signOut).not.toHaveBeenCalled();
        vi.advanceTimersByTime(1);
        expect(mocks.signOut).toHaveBeenCalledTimes(1);
    } finally {
        vi.useRealTimers();
    }
});

it('stays signed in when the delete-library job fails', async () => {
    vi.useFakeTimers();
    try {
        await library.deleteLibrary();
        mocks.trackJob.mock.calls[0][1].onSettled({ status: 'failed' });
        vi.advanceTimersByTime(60_000);
        expect(mocks.signOut).not.toHaveBeenCalled();
    } finally {
        vi.useRealTimers();
    }
});

it('signs out at once when an older server answers with no job', async () => {
    fetchMock.mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'ok' }) });
    expect(await library.deleteLibrary()).toBe('');
    expect(mocks.trackJob).not.toHaveBeenCalled();
    expect(mocks.signOut).toHaveBeenCalledTimes(1);
});

it('checks the delete-library password on core, apart from the archive request that carries its proof', async () => {
    fetchMock.mockResolvedValueOnce({ ok: true, json: async () => ({ proof: 'signed' }) });
    expect(await library.verifyLibraryPassword('pw')).toBe('signed');
    expect(fetchMock.mock.calls[0][0]).toBe('https://core/api/library/verify-password');
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ password: 'pw' });

    await library.requestLibraryClean('signed');
    expect(fetchMock.mock.calls[1][0]).toBe('https://archive/api/library/clean/request');
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ proof: 'signed' });
});

it('tells a wrong password from other failures, and a failed send from an expired proof', async () => {
    fetchMock.mockResolvedValueOnce({ ok: false, status: 401, json: async () => ({ error: 'Incorrect password.' }) });
    await expect(library.verifyLibraryPassword('bad')).rejects.toBeInstanceOf(library.WrongPasswordError);
    fetchMock.mockResolvedValueOnce({ ok: false, status: 429, json: async () => ({ error: 'Too many attempts. Please wait and try again.' }) });
    await expect(library.verifyLibraryPassword('bad')).rejects.toThrow('Too many attempts.');

    fetchMock.mockResolvedValueOnce({ ok: false, status: 401, json: async () => ({ error: 'Please confirm your password again.', code: 'reauth_required' }) });
    await expect(library.requestLibraryClean('old')).rejects.toMatchObject({ status: 401, code: 'reauth_required' });
    fetchMock.mockResolvedValueOnce({ ok: false, status: 502, json: async () => ({ error: 'Could not send confirmation email(s). Please try again.' }) });
    await expect(library.requestLibraryClean('ok')).rejects.toMatchObject({ status: 502 });
});

it('allows token-bound invitation info/accept without a signed-in session', async () => {
    mocks.token.mockResolvedValue(null);
    await library.getInviteInfo('a+b');
    await library.acceptInvite('token', 'password');
    expect(fetchMock.mock.calls[0][0]).toBe('https://core/api/library/invite/info?token=a%2Bb');
    expect(fetchMock.mock.calls[0][1].headers.Authorization).toBeUndefined();
    expect(mocks.storeToken).toHaveBeenCalledWith('replacement');
    await expect(library.renameLibrary('Name')).rejects.toThrow('not signed in');
    expect(fetchMock).toHaveBeenCalledTimes(2);
});
