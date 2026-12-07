// Client for the shared-library endpoints (/api/library/*).
//
// Several endpoints (switch, leave, accept, change-password) re-issue the
// Photostore session token; whenever a response carries a `token` we persist it
// via passwordAuth.setSessionToken so subsequent calls use the new active
// library / token version.

import { resolveApiUrl } from './apiClient';
import { publishLibraryChange } from './libraryChanges';
import { getAccessToken, signOut } from './authClient';
import { trackJob } from './jobTracker';
import * as passwordAuth from './passwordAuthClient';

interface LibrarySummary {
    libraryId: string;
    name: string;
    ownerUserId: string;
    isOwner: boolean;
}

export interface LibraryMember {
    userId: string;
    email: string;
    isOwner: boolean;
    isSelf: boolean;
}

export interface PendingInvite {
    inviteId: string;
    email: string;
    targetType: string;
    expiresAt: number;
}

// A join invitation other libraries sent to the signed-in account.
export interface ReceivedInvite {
    inviteId: string;
    libraryId: string;
    libraryName: string;
    invitedBy: string;
    expiresAt: number;
}

export interface MembersResponse {
    libraryId: string;
    name: string;
    ownerUserId: string;
    isOwner: boolean;
    members: LibraryMember[];
    maxMembers: number;
    pendingInvites?: PendingInvite[];
    invitationsForYou?: ReceivedInvite[];
    cleanupInfo?: CleanupInfo;
}

export interface MineResponse {
    activeLibraryId: string;
    libraries: LibrarySummary[];
    maxMembers: number;
    cleanupInfo?: CleanupInfo;
    // The deployment's owner account: may list every library (getPlatformLibraries).
    isPlatformAdmin?: boolean;
    // Non-zero while the administrator has stopped the active library (read-only, no downloads).
    suspendedAt?: number;
}

export interface LibrarySuspension {
    suspendedAt: number;
    suspendedBy: string;
    reason: string;
}

export interface PlatformLibrary {
    libraryId: string;
    name: string;
    ownerUserId: string;
    ownerEmail: string;
    createdAt: number;
    members: { userId: string; email: string; isOwner: boolean; joinedAt: number }[];
    cleanupInfo?: CleanupInfo;
    suspension?: LibrarySuspension | null;
}

export interface InviteInfo {
    valid: boolean;
    email?: string;
    targetType?: string;
    libraryName?: string;
    accountExists?: boolean;
    needsPassword?: boolean;
}

const parseError = async (response: Response, fallback: string): Promise<string> => {
    try {
        const body = await response.json();
        return body?.error || fallback;
    } catch {
        return fallback;
    }
};

// Attach the Bearer token when a session exists. `requireAuth: false` lets the
// unauthenticated invite flows (info / new-account accept) proceed without one.
const authedFetch = async (
    path: string,
    init: RequestInit = {},
    requireAuth = true,
): Promise<Response> => {
    const token = await getAccessToken();
    if (!token && requireAuth) {
        throw new Error('You are not signed in.');
    }
    const headers: Record<string, string> = {
        ...(init.body ? { 'Content-Type': 'application/json' } : {}),
        ...((init.headers as Record<string, string>) || {}),
    };
    if (token) {
        headers.Authorization = `Bearer ${token}`;
    }
    return fetch(resolveApiUrl(path, init.method || 'GET'), { ...init, headers });
};

// If a response re-issued a session token, persist it before returning the body.
const storeTokenIfPresent = (body: unknown): void => {
    const token = (body as { token?: string } | null)?.token;
    if (token) {
        passwordAuth.setSessionToken(String(token));
    }
};

export const getMine = async (): Promise<MineResponse> => {
    const response = await authedFetch('/api/library/mine');
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not load your libraries.'));
    }
    return response.json();
};

// Platform admin only: every library on this deployment with its owner and members.
export const getPlatformLibraries = async (): Promise<PlatformLibrary[]> => {
    const response = await authedFetch('/api/library/all');
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not load libraries.'));
    }
    return (await response.json()).libraries ?? [];
};

// Platform admin only: stop a library (read-only for its members, no downloads) or resume it.
export const setLibraryStopped = async (
    libraryId: string,
    stopped: boolean,
    reason = '',
): Promise<LibrarySuspension | null> => {
    const action = stopped ? 'suspend' : 'resume';
    const response = await authedFetch(`/api/library/all/${encodeURIComponent(libraryId)}/${action}`, {
        method: 'POST',
        body: JSON.stringify(stopped ? { reason } : {}),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, stopped ? 'Could not stop the library.' : 'Could not resume the library.'));
    }
    return (await response.json()).suspension ?? null;
};

// Upper-end estimate of what a library costs to run this calendar month (transparency, not a bill).
export interface LibraryCost {
    month: string;
    currency: string;
    storage: { photos: number; originalBytes: number; billedBytes: number; cost: number };
    upload: { photos: number; bytes: number; cost: number };
    processing: { photos: number; cost: number };
    total: number;
}

const fetchCost = async (path: string): Promise<LibraryCost> => {
    const response = await authedFetch(path);
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not estimate costs.'));
    }
    return response.json();
};

// The owner's active library.
export const getLibraryCost = (): Promise<LibraryCost> => fetchCost('/api/library/cost');

// Platform admin only: any library.
export const getPlatformLibraryCost = (libraryId: string): Promise<LibraryCost> => (
    fetchCost(`/api/library/all/${encodeURIComponent(libraryId)}/cost`)
);

export const getMembers = async (): Promise<MembersResponse> => {
    const response = await authedFetch('/api/library/members');
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not load members.'));
    }
    return response.json();
};

export const sendInvite = async (email: string, targetType: 'join' | 'fresh'): Promise<void> => {
    const response = await authedFetch('/api/library/invite', {
        method: 'POST',
        body: JSON.stringify({ email, targetType }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not send the invitation.'));
    }
};

export const revokePendingInvite = async (inviteId: string): Promise<void> => {
    const response = await authedFetch('/api/library/invite/revoke', {
        method: 'POST',
        body: JSON.stringify({ inviteId }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not revoke that invitation.'));
    }
};

export const acceptReceivedInvite = async (invite: Pick<ReceivedInvite, 'libraryId' | 'inviteId'>): Promise<void> => {
    const response = await authedFetch('/api/library/invitations/accept', {
        method: 'POST',
        body: JSON.stringify({ libraryId: invite.libraryId, inviteId: invite.inviteId }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not accept that invitation.'));
    }
};

export const declineReceivedInvite = async (invite: Pick<ReceivedInvite, 'libraryId' | 'inviteId'>): Promise<void> => {
    const response = await authedFetch('/api/library/invitations/decline', {
        method: 'POST',
        body: JSON.stringify({ libraryId: invite.libraryId, inviteId: invite.inviteId }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not decline that invitation.'));
    }
};

export const getInviteInfo = async (token: string): Promise<InviteInfo> => {
    const response = await authedFetch(
        `/api/library/invite/info?token=${encodeURIComponent(token)}`,
        {},
        false,
    );
    if (!response.ok) {
        return { valid: false };
    }
    return response.json();
};

export const acceptInvite = async (
    token: string,
    password?: string,
    // Names the new account's own library (only used for "start their own library" invites).
    libraryName?: string,
): Promise<{ activeLibraryId: string; newAccount: boolean }> => {
    const body: Record<string, string> = { token };
    if (password) body.password = password;
    if (password && libraryName?.trim()) body.libraryName = libraryName.trim();
    const response = await authedFetch(
        '/api/library/invite/accept',
        { method: 'POST', body: JSON.stringify(body) },
        false,
    );
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not accept this invitation.'));
    }
    const result = await response.json();
    storeTokenIfPresent(result);
    return { activeLibraryId: String(result.activeLibraryId || ''), newAccount: Boolean(result.newAccount) };
};

export const switchLibrary = async (libraryId: string): Promise<string> => {
    const response = await authedFetch('/api/library/switch', {
        method: 'POST',
        body: JSON.stringify({ libraryId }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not switch libraries.'));
    }
    const body = await response.json();
    storeTokenIfPresent(body);
    return String(body.activeLibraryId || libraryId);
};

export const renameLibrary = async (name: string): Promise<void> => {
    const response = await authedFetch('/api/library/rename', {
        method: 'POST',
        body: JSON.stringify({ name }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not rename the library.'));
    }
};

export const removeMember = async (userId: string): Promise<void> => {
    const response = await authedFetch('/api/library/members/remove', {
        method: 'POST',
        body: JSON.stringify({ userId }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not remove that member.'));
    }
};

export const leaveLibrary = async (libraryId: string): Promise<string> => {
    const response = await authedFetch('/api/library/leave', {
        method: 'POST',
        body: JSON.stringify({ libraryId }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not leave that library.'));
    }
    const body = await response.json();
    storeTokenIfPresent(body);
    return String(body.activeLibraryId || '');
};

// Hand the active library to another member. Password mode sends the proof from
// verifyLibraryPassword; otherwise the new owner's email is typed back to confirm.
export const transferOwnership = async (
    userId: string,
    confirmation: { proof?: string; confirmEmail?: string },
): Promise<void> => {
    const response = await authedFetch('/api/library/transfer', {
        method: 'POST',
        body: JSON.stringify({ userId, ...confirmation }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not hand over the library.'));
    }
};

// How long the "Library deleted" notice stays before the browser signs out.
export const DELETE_SIGN_OUT_DELAY_MS = 3000;

/**
 * Starts deleting the library as a server job and follows it in the job tray ("Deleting your library… 40%").
 * The server removes the account last, so the session works until the job ends. When the job is done the
 * notice shows, then the browser signs out. A failed job keeps the library and the account, and its
 * notice says why. Returns the job id. A server from before the job has already removed the account:
 * the browser signs out at once and the id is empty.
 */
export const deleteLibrary = async (): Promise<string> => {
    const response = await authedFetch('/api/library', { method: 'DELETE' });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not delete the library.'));
    }
    const body = await response.json().catch(() => ({})) as { jobId?: string };
    const jobId = typeof body?.jobId === 'string' ? body.jobId : '';
    if (!jobId) {
        void signOut();
        return '';
    }
    trackJob(jobId, {
        label: 'Deleting your library…',
        notify: true,
        onSettled: (view) => {
            if (view.status === 'done') window.setTimeout(() => { void signOut(); }, DELETE_SIGN_OUT_DELAY_MS);
        },
    });
    return jobId;
};

export interface CleanRequestResult {
    status: string;
    requiresAdditionalApproval: boolean;
    sentTo: string[];
    expiresIn: number;
}

// Why a clean request failed, so the caller can tell "try the email again" (a
// send failure) from "ask for the password again" (the proof ran out).
export class CleanRequestError extends Error {
    constructor(message: string, readonly status: number, readonly code?: string) {
        super(message);
        this.name = 'CleanRequestError';
    }
}

// Step 1 of "Clean library", password mode only: core checks the owner's
// password and returns a short-lived proof the clean request must carry. The
// archive that sends the email never sees the password. Throws WrongPassword
// for a bad password, an ordinary Error for anything else (throttled, offline).
export class WrongPasswordError extends Error {
    constructor() {
        super('That password isn’t right.');
        this.name = 'WrongPasswordError';
    }
}

export const verifyLibraryPassword = async (password: string): Promise<string> => {
    const response = await authedFetch('/api/library/verify-password', {
        method: 'POST',
        body: JSON.stringify({ password }),
    });
    if (response.status === 401) throw new WrongPasswordError();
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not check the password.'));
    }
    return String((await response.json()).proof || '');
};

// Step 2: an emailed, single-use confirmation link is sent to the owner — plus
// one other member, picked at random, if the library is shared. `proof` comes
// from verifyLibraryPassword (password mode only).
export const requestLibraryClean = async (proof?: string): Promise<CleanRequestResult> => {
    const response = await authedFetch('/api/library/clean/request', {
        method: 'POST',
        body: JSON.stringify(proof ? { proof } : {}),
    });
    if (!response.ok) {
        let code: string | undefined;
        let message = 'Could not start the cleanup confirmation.';
        try {
            const body = await response.json();
            code = body?.code;
            message = body?.error || message;
        } catch { /* keep the fallback */ }
        throw new CleanRequestError(message, response.status, code);
    }
    return response.json();
};

export interface CleanConfirmResult {
    status: string;
    jobId?: string;
    queued?: boolean;
}

// Step 2: each required approver opens their emailed link (see
// LibraryCleanApprovalDialog) and this is called while signed in as that account.
export const confirmLibraryClean = async (token: string): Promise<CleanConfirmResult> => {
    const response = await authedFetch('/api/library/clean/confirm', {
        method: 'POST',
        body: JSON.stringify({ token }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not confirm the cleanup.'));
    }
    const result: CleanConfirmResult = await response.json();
    // A status signal, not a photo mutation: confirmation may still be awaiting
    // another approver. Do not invalidate galleries before cleanup executes.
    publishLibraryChange('library-cleanup', [], { jobId: result.jobId, notifyCurrentTab: true });
    return result;
};

export interface CleanStatusResult {
    status: string;
    result?: { photosDeleted?: number; blobsDeleted?: number; blobErrors?: number };
    error?: string;
}

export interface CleanConfirmationStatus extends CleanStatusResult {
    jobId?: string;
}

export const getLibraryCleanConfirmationStatus = async (token: string): Promise<CleanConfirmationStatus> => {
    const response = await authedFetch(`/api/library/clean/confirmation-status?token=${encodeURIComponent(token)}`, { cache: 'no-store' });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not load cleanup status.'));
    }
    return response.json();
};

export const getLibraryCleanStatus = async (jobId: string): Promise<CleanStatusResult> => {
    const response = await authedFetch(`/api/library/clean/status?jobId=${encodeURIComponent(jobId)}`);
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not check cleanup status.'));
    }
    return response.json();
};

export interface CleanupInfo {
    lastCleanupStatus: string;
    lastCleanupTime: number;
    lastCleanupPhotosDeleted: number;
    lastCleanupBlobsDeleted: number;
    lastCleanupError: string;
}

export const getLibraryCleanupInfo = async (): Promise<CleanupInfo> => {
    const response = await authedFetch('/api/library/cleanup-info');
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not check cleanup info.'));
    }
    return response.json();
};

export interface DownloadRequestResult {
    status: string;
    jobId?: string;
}

// Kicks off a "download entire library" export job. The backend de-dupes
// concurrent requests for the same library, so calling this again while a
// prior export is still queued/running just returns that job's id.
export const requestLibraryDownload = async (): Promise<DownloadRequestResult> => {
    const response = await authedFetch('/api/library/download/request', { method: 'POST' });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not start the library export.'));
    }
    return response.json();
};

interface DownloadPart {
    partIndex: number;
    downloadUrl: string;
    expiresAt: string;
    photosIncluded: number;
    sizeBytes: number;
}

export interface DownloadStatusResult {
    status: string;
    result?: {
        // Present once the export is done: one entry per size-capped ZIP part
        // (large libraries can produce several -- see LIBRARY_EXPORT_PART_MAX_BYTES).
        parts?: DownloadPart[];
        photosIncluded?: number;
        photosSkipped?: number;
        sizeBytes?: number;
        // Present while still running: live progress from the export's
        // periodic heartbeat, absent once 'parts' is present.
        photosCompleted?: number;
        photosTotal?: number;
    };
    error?: string;
}

export const getLibraryDownloadStatus = async (jobId: string): Promise<DownloadStatusResult> => {
    const response = await authedFetch(`/api/library/download/status?jobId=${encodeURIComponent(jobId)}`);
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not check export status.'));
    }
    return response.json();
};

interface ExportManifestFile {
    filename: string;
    blobName: string;
}

export interface ExportManifestPage {
    // One SAS shared by every file on every page of this export, not one per
    // file -- signing a container-scoped token costs the backend the same as
    // signing a single blob URL, so doing it once per page instead of once
    // per row is what actually keeps a 500k-file export cheap for the
    // backend. Build each file's URL as `${baseUrl}/${encodeURIComponent(blobName)}?${sas}`.
    baseUrl: string;
    sas: string;
    files: ExportManifestFile[];
    nextCursor: string | null;
}

// One page of {filename, blobName} entries for the client-orchestrated
// export (see services/libraryExportDownloader.ts) -- the browser downloads
// every original file directly from blob storage instead of waiting on a
// server-built zip. Pass the previous page's nextCursor to continue; omit it
// (or pass null) to start from the beginning of the library.
export const getLibraryExportManifestPage = async (cursor?: string | null): Promise<ExportManifestPage> => {
    const qs = cursor ? `?cursor=${encodeURIComponent(cursor)}` : '';
    const response = await authedFetch(`/api/library/export/manifest${qs}`);
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not list the library for export.'));
    }
    return response.json();
};


// --- Download library (services/libraryDownload, docs/library-download-dedicated.md) ---

export interface DownloadToken {
    baseUrl: string;
    sas: string;
    expiresAt: string;
}

export interface DownloadInfo {
    libraryName: string;
    albums: Array<{ id: string; name: string; photos: string[] }>;
    people: Array<{ id: string; name: string }>;
}

// The whole library as NDJSON, one file per line. Returned unparsed so the caller can stream it.
export const getLibraryDownloadManifest = async (signal?: AbortSignal): Promise<Response> => {
    const response = await authedFetch('/api/library/download/manifest', { signal });
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not list the library.'));
    }
    return response;
};

export const getLibraryDownloadToken = async (): Promise<DownloadToken> => {
    const response = await authedFetch('/api/library/download/token');
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not prepare download links.'));
    }
    return response.json();
};

export const getLibraryDownloadInfo = async (): Promise<DownloadInfo> => {
    const response = await authedFetch('/api/library/download/info');
    if (!response.ok) {
        throw new Error(await parseError(response, 'Could not read albums and people.'));
    }
    return response.json();
};
