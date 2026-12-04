
export interface UploadProgress {
    uploadedCount: number;
    totalCount: number;
    failedCount: number;
    skippedDuplicateCount: number;
    mbPerSecond?: number;
}

/** The round icon a notification gets: problems red, then uploads, people, shared albums, invites. */
export type NotificationKind = 'warn' | 'paused' | 'upload' | 'people' | 'share' | 'invite' | 'info';

/** The one notification entry an upload keeps for its whole life; it changes state in place.
 *  The times (ms) feed its history line: "Paused 10:19 · resumed 10:21 · cancelled 10:34". */
export interface UploadStory {
    sessionId: string;
    state: 'uploading' | 'paused' | 'done' | 'cancelled' | 'failed';
    pausedAt?: number;
    resumedAt?: number;
    cancelledAt?: number;
}

export interface AppNotification {
    id: string;
    // Set when the source knows better than the title-based guess (see notificationKind).
    kind?: NotificationKind;
    title: string;
    details: string;
    timestamp: number;
    unread: boolean;
    progress?: UploadProgress;
    uploadSessionId?: string;
    // A few of the photos a finished upload added (library filenames), drawn as a thumbnail strip.
    photos?: string[];
    // A finished upload still waiting on the server's "All processed in N minutes" summary.
    // `restore` is the upload wording the entry shows again if the watch ends without a summary.
    processing?: { sessionId: string; since: number; restore?: { title: string; details: string } };
    // A pending invite about to end; the panel offers Resend.
    inviteId?: string;
    // One upload's single entry as it moves through its life (see UploadStory). Persisted with the entry.
    story?: UploadStory;
    // Ephemeral (in-memory) button shown on the preview, e.g. Undo or Retry.
    action?: { label: string; onClick: () => void };
}

type PersistedUploadFileStatus = 'pending' | 'uploading' | 'finalizing' | 'done' | 'failed';

export interface PersistedUploadFile {
    waveItemKey?: string;
    waveAcceptedFilename?: string;
    key: string;
    name: string;
    size: number;
    type: string;
    lastModified: number;
    uploadedBytes: number;
    skippedDuplicate: boolean;
    status: PersistedUploadFileStatus;
    uploadId?: string;
    blobName?: string;
    blockIds?: string[];
    chunkSizeBytes?: number;
    error?: string;
    // Small best-effort JPEG data URL captured at the moment this file was
    // marked failed (while its bytes were still in memory), so the paused-
    // upload UI can show what a file looked like instead of just its name --
    // capped per-session (see MAX_FAILED_FILE_PREVIEWS) since it's stored in
    // the persisted session written to localStorage.
    previewDataUrl?: string;
}

export interface PersistedUploadSession {
    resumedFromSessionId?: string;
    waveAdmissionFailed?: boolean;
    waveOperationId?: string;
    waveScope?: string;
    id: string;
    createdAt: number;
    files: PersistedUploadFile[];
    /** Files already finished and dropped from `files`; a resumed run adds them back into its counts. */
    completedCount?: number;
    completedSkippedCount?: number;
}

export interface UploadProfile {
    fileParallelism: number;
    chunkSizeBytes: number;
    reason: string;
}

