import type { BrowserProcessingAction } from '../../components/AppServicesProvider';

/** The five jobs Tools is split into: tabs on a desktop, a list of pages on a phone. */
export const TOOLS_SECTIONS = ['Health', 'Workbench', 'Repair', 'History', 'Diagnostics'] as const;
export type ToolsSection = typeof TOOLS_SECTIONS[number];

/** Plain step names -> the browser-processing actions AppServicesProvider runs, in pipeline order. */
export const STEP_ACTIONS: Record<string, BrowserProcessingAction> = {
    Preview: 'preview',
    Thumbnails: 'thumbnails',
    'Date & camera': 'exif',
    'Text in photos': 'ocr',
    Tags: 'vision',
    Places: 'map',
    Faces: 'faces',
};

export const INDEX_KINDS: Array<{ kind: string; title: string; note: string }> = [
    { kind: 'sort', title: 'Photo order', note: 'Sorting by date' },
    { kind: 'lexical', title: 'Search', note: 'Words and tags' },
    { kind: 'albums', title: 'Albums', note: 'Which photo is in which album' },
    { kind: 'people', title: 'People', note: 'Which person is in which photo' },
];

export type PillTone = 'ok' | 'run' | 'bad' | 'mut';
export interface Pill { tone: PillTone; text: string; }
export interface IndexDetail { ready: boolean; dirty: boolean; updated_at?: string; }

/** Ready / Working / Needs attention. `loaded` is false until the first status response, so a cold indexer reads as checking. */
export const indexPill = (status: IndexDetail | undefined, loaded: boolean, rebuilding: boolean): Pill => {
    if (rebuilding) return { tone: 'run', text: 'Working' };
    if (!loaded) return { tone: 'mut', text: 'Checking' };
    if (!status || !status.ready) return { tone: 'bad', text: 'Not built' };
    if (status.dirty) return { tone: 'bad', text: 'Out of date' };
    return { tone: 'ok', text: 'Ready' };
};

export const indexNeedsAttention = (pill: Pill): boolean => pill.tone === 'bad';

export type RepairGroup = 'Photos and videos' | 'Search' | 'People and faces' | 'Check specific photos' | 'Clean-up';
export const REPAIR_GROUPS: RepairGroup[] = ['Photos and videos', 'Search', 'People and faces', 'Check specific photos', 'Clean-up'];

export interface RepairDef {
    id: string;
    group: RepairGroup;
    title: string;
    desc: string;
    button: string;
    /** Noun used in "<name> queued" results. */
    queuedName: string;
    /** Backend route + body for the queue-style admin repairs; the rest have their own runner. */
    admin?: { path: string; body: Record<string, unknown> };
    danger?: boolean;
    /** What the confirmation says about duration, after the photo count. */
    duration: 'library' | 'minutes';
    /** What the confirmation says the action does, finishing the sentence "This ...". */
    effect: string;
}

export const BACKFILL_PATH = '/api/admin/backfill/photos';

export const REPAIRS: RepairDef[] = [
    {
        id: 'backfill', group: 'Photos and videos', title: 'Re-run everything', button: 'Run', queuedName: 'Re-run',
        desc: 'Thumbnails, date and camera, text, tags, places and faces for every photo.',
        admin: { path: BACKFILL_PATH, body: { repair: true, confirm: 'BACKFILL_ALL_PHOTOS' } },
        duration: 'library', effect: 'checks every photo again',
    },
    {
        id: 'live-clips', group: 'Photos and videos', title: 'Attach Live Photo clips', button: 'Attach', queuedName: 'Live Photo clip attaching',
        desc: 'A Live Photo arrives as a photo plus a 2–3 second clip. Join each clip to its photo.',
        duration: 'minutes', effect: 'joins each Live Photo clip to its photo',
    },
    {
        id: 'stuck-uploads', group: 'Photos and videos', title: 'Fix stuck uploads', button: 'Check', queuedName: 'Stuck upload check',
        desc: 'Finish uploads that stopped part-way and left photos out of the library.',
        duration: 'minutes', effect: 'looks for uploads that stopped part-way',
    },
    {
        id: 'vector-index', group: 'Search', title: 'Rebuild the search index', button: 'Rebuild', queuedName: 'Search index rebuild',
        desc: 'Recalculate the “find by meaning” search from current photo data.',
        admin: { path: '/api/admin/vector-index/rebuild', body: { repair: true, confirm: 'REBUILD_VECTOR_INDEX' } },
        duration: 'library', effect: 'recalculates the search for every photo',
    },
    {
        id: 'dedupe-faces', group: 'People and faces', title: 'Remove duplicate faces', button: 'Run', queuedName: 'Duplicate face removal',
        desc: 'Find faces stored twice and keep one.',
        admin: { path: '/api/admin/people/dedupe-faces', body: { repair: true, dryRun: false, confirm: 'DEDUPE_FACES' } },
        duration: 'minutes', effect: 'finds faces stored twice and keeps one of each',
    },
    {
        id: 'people-index', group: 'People and faces', title: 'Rebuild the people index', button: 'Rebuild', queuedName: 'People index rebuild',
        desc: 'Use this if people are not appearing on their photos.',
        admin: { path: '/api/admin/people/rebuild-photo-people-index', body: { repair: true, dryRun: false, confirm: 'REBUILD_PEOPLE_INDEX' } },
        duration: 'minutes', effect: 'works out again which person is in which photo',
    },
    {
        id: 'stale-memberships', group: 'People and faces', title: 'Fix half-finished merges', button: 'Repair', queuedName: 'Merge repair',
        desc: 'Repair people left inconsistent by an interrupted merge or split.',
        admin: { path: '/api/admin/people/repair-stale-memberships', body: { repair: true, dryRun: false, confirm: 'REPAIR_STALE_MEMBERSHIPS' } },
        duration: 'minutes', effect: 'repairs people left inconsistent by an interrupted merge or split',
    },
    {
        id: 'unblock-faces', group: 'People and faces', title: 'Bring back held-back faces', button: 'Run', queuedName: 'Held-back face release',
        desc: 'Let faces held back as low confidence be grouped again.',
        admin: { path: '/api/admin/people/unblock-low-confidence-faces', body: { repair: true, dryRun: false, confirm: 'UNBLOCK_LOW_CONFIDENCE_FACES' } },
        duration: 'minutes', effect: 'lets faces that were held back as low confidence be grouped again',
    },
    {
        id: 'suppress-faces', group: 'People and faces', title: 'Hide false faces', button: 'Run', queuedName: 'False face hiding',
        desc: 'Hide shapes flagged as probably not faces from groups and counts.',
        admin: { path: '/api/admin/people/suppress-suspicious-faces', body: { repair: true, dryRun: false, confirm: 'SUPPRESS_SUSPICIOUS_FACES' } },
        duration: 'minutes', effect: 'hides shapes flagged as probably not faces from groups and counts',
    },
    {
        id: 'face-counts', group: 'People and faces', title: 'Fix face counts', button: 'Repair', queuedName: 'Face count repair',
        desc: 'Add back faces missing from a person’s count, for example after a merge that timed out.',
        duration: 'minutes', effect: 'adds back faces that are missing from a person’s count',
    },
    {
        id: 'purge', group: 'Clean-up', title: 'Delete leftover data', button: 'Delete…', queuedName: 'Leftover data deletion', danger: true,
        desc: 'Remove rows and files left behind by photos that no longer exist. Photos you can see are never touched.',
        admin: { path: '/api/admin/photos/purge-orphaned-data', body: { repair: true, dryRun: false, confirm: 'PURGE_ORPHANED_PHOTO_DATA' } },
        duration: 'minutes', effect: 'removes rows and files left behind by photos that no longer exist. Photos you can see are never touched',
    },
];

// Mock-up estimate: about 9,000 photos take roughly 2 hours.
const SECONDS_PER_PHOTO = 0.8;

const roughDuration = (seconds: number): string => {
    const minutes = Math.max(1, Math.round(seconds / 60));
    if (minutes < 60) return minutes === 1 ? 'about a minute' : `about ${minutes} minutes`;
    const hours = Math.round(minutes / 30) / 2;
    return hours === 1 ? 'roughly 1 hour' : `roughly ${hours} hours`;
};

const photoCountText = (count: number | null): string => `${count === null ? 'your' : count.toLocaleString('en')} photo${count === 1 ? '' : 's'}`;

/** What the confirmation says: what, how many, how long, and that it cannot be stopped. */
export const confirmCopy = (def: RepairDef, photoCount: number | null, libraryName: string): { title: string; message: string; confirmLabel: string } => {
    const where = libraryName ? ` in ${libraryName}` : '';
    const how = def.duration === 'library' && photoCount
        ? `${photoCountText(photoCount)}${where} will take ${roughDuration(photoCount * SECONDS_PER_PHOTO)}`
        : `This can take a few minutes${photoCount ? ` for ${photoCountText(photoCount)}${where}` : ''}`;
    const message = def.duration === 'library' && photoCount
        ? `This ${def.effect}. ${how}, you can close the page, and it cannot be stopped once it has started. Photos stay visible the whole time.`
        : `This ${def.effect}. ${how}, you can close the page, and it cannot be stopped once it has started.`;
    return { title: `${def.title}?`, message, confirmLabel: def.title };
};

export interface HistoryEntry {
    actionId?: string; action?: string; steps?: string[]; scope?: string; filenameCount?: number;
    outcome?: 'success' | 'partial' | 'failed' | null; detail?: string | null; createdAt?: string;
}

// Names written to History before the plain-word rename.
const LEGACY_ACTIONS: Record<string, string> = {
    Backfill: 'Re-run everything',
    'Vector index rebuild': 'Rebuild the search index',
    'Face dedupe': 'Remove duplicate faces',
    'People index rebuild': 'Rebuild the people index',
    'Repair stale memberships': 'Fix half-finished merges',
    'Unblock low-confidence faces': 'Bring back held-back faces',
    'Suppress suspicious faces': 'Hide false faces',
    'Purge orphaned photo data': 'Delete leftover data',
};
const LEGACY_STEPS: Record<string, string> = { EXIF: 'Date & camera', OCR: 'Text in photos', Vision: 'Tags', Geo: 'Places' };

export interface HistoryRow { title: string; sub: string; pill: Pill | null; }

const whenLabel = (iso: string | undefined, now: Date): string => {
    if (!iso) return '';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '';
    const time = date.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
    const day = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    const days = Math.round((day(now) - day(date)) / 86_400_000);
    if (days === 0) return `Today ${time}`;
    if (days === 1) return `Yesterday ${time}`;
    return `${date.getDate()} ${date.toLocaleString('en-GB', { month: 'short' })} ${time}`;
};

/** One history entry in plain words: what it was, when, and the reason in a sentence when it did not work. */
export const describeHistoryEntry = (h: HistoryEntry, now: Date = new Date()): HistoryRow => {
    const raw = h.action ?? 'Action';
    const named = LEGACY_ACTIONS[raw] ?? raw;
    const onPhotos = typeof h.filenameCount === 'number' && h.filenameCount > 0;
    const plain = named === 'reprocess' || named === 'Re-run';
    const title = plain
        ? (onPhotos ? `Re-run · ${h.filenameCount} photo${h.filenameCount === 1 ? '' : 's'}` : 'Re-run on the whole library')
        : named;
    const steps = (h.steps ?? []).map((s) => LEGACY_STEPS[s] ?? s).filter((s) => s !== raw && s !== named);
    const when = whenLabel(h.createdAt, now);
    const problem = h.outcome && h.outcome !== 'success' ? h.detail ?? '' : '';
    const sub = [plain ? steps.join(', ') : '', when, problem].filter(Boolean).join(' · ');
    const pill: Pill | null = h.outcome === 'success' ? { tone: 'ok', text: 'Done' }
        : h.outcome === 'partial' ? { tone: 'run', text: 'Partly done' }
            : h.outcome === 'failed' ? { tone: 'bad', text: 'Failed' } : null;
    return { title, sub, pill };
};
