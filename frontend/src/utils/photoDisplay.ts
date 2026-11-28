// .ari (ARRIRAW), .gpr (GoPro VC-5), and .lri (Light L16) are deliberately excluded:
// LibRaw has no decoder for .ari/.lri at all, and the bundled WASM build only ships
// a stub VC-5 decoder for .gpr (the real one requires GoPro's non-free gpr_sdk) --
// all three always fail decoder.open()/unpack(), so listing them here only costs
// every upload a guaranteed-failed browser attempt before falling back to the backend.
const SUPPORTED_RAW_EXTENSIONS = [
    '3fr', 'arw', 'bay', 'cap', 'cr2', 'cr3', 'crw', 'dcr',
    'dcs', 'dng', 'drf', 'eip', 'erf', 'fff', 'iiq', 'k25', 'kdc',
    'mdc', 'mef', 'mos', 'mrw', 'nef', 'nrw', 'orf', 'ori', 'pef', 'ptx', 'pxn',
    'raf', 'raw', 'rw2', 'rwl', 'rwz', 'sr2', 'srf', 'srw', 'sti', 'tif', 'tiff', 'x3f',
] as const;

export const SUPPORTED_VIDEO_EXTENSIONS = [
    '3g2', '3gp', 'avi', 'm2ts', 'm4v', 'mkv', 'mov', 'mp4',
    'mpeg', 'mpg', 'mts', 'webm', 'wmv', 'asf', 'flv', 'm2v', 'mxf', 'ogv', 'ts', 'vob', 'braw', 'r3d', 'crm', 'nev',
] as const;

const SUPPORTED_HEIC_EXTENSIONS = ['heic', 'heif', 'hif'] as const;

// JPEG XL: Pillow decodes it server-side (backend/image_utils.py), but no
// mainstream browser renders it natively via <img src>, so like HEIC/RAW it
// always needs a backend-converted JPEG preview.
const SUPPORTED_JXL_EXTENSIONS = ['jxl'] as const;

// Every extension the server accepts for upload: must equal ALLOWED_EXTENSIONS
// in backend/image_utils.py (backend/tests/test_upload_extension_parity.py
// checks it). Anything else, e.g. the .aae edit sidecars Apple Photos exports
// beside edited originals, is rejected at upload init on every attempt, so the
// selection handler drops it before registration instead of counting it failed.
export const UPLOADABLE_EXTENSIONS = new Set<string>([
    // Browser-native and Pillow-decoded stills
    'jpg', 'jpeg', 'png', 'webp', 'bmp', 'gif', 'tif', 'tiff', 'heic', 'heif', 'hif', 'jxl',
    // RAW, including the backend-only formats excluded from SUPPORTED_RAW_EXTENSIONS above
    '3fr', 'ari', 'arw', 'bay', 'cap', 'cr2', 'cr3', 'crw', 'dcr', 'dcs', 'dng', 'drf',
    'eip', 'erf', 'fff', 'gpr', 'iiq', 'k25', 'kdc', 'lri', 'mdc', 'mef', 'mos', 'mrw',
    'nef', 'nrw', 'orf', 'ori', 'pef', 'ptx', 'pxn', 'raf', 'raw', 'rw2', 'rwl', 'rwz',
    'sr2', 'srf', 'srw', 'sti', 'x3f',
    // Video
    '3g2', '3gp', 'asf', 'avi', 'braw', 'crm', 'flv', 'm2ts', 'm2v', 'm4v', 'mkv', 'mov',
    'mp4', 'mpeg', 'mpg', 'mts', 'mxf', 'nev', 'ogv', 'r3d', 'ts', 'vob', 'webm', 'wmv',
]);

// Chrome's File System Access picker greys out everything else by default
// (the "All files" option stays available). Chrome matches on these
// extensions, so RAW and video types without a well-known MIME still work.
export const UPLOAD_PICKER_TYPES = [{
    description: 'Photos and videos',
    accept: { 'image/*': Array.from(UPLOADABLE_EXTENSIONS, (extension) => `.${extension}`) },
}];

const RAW_EXTENSIONS = new Set<string>(SUPPORTED_RAW_EXTENSIONS);
const VIDEO_EXTENSIONS = new Set<string>(SUPPORTED_VIDEO_EXTENSIONS);
const HEIC_EXTENSIONS = new Set<string>(SUPPORTED_HEIC_EXTENSIONS);
const JXL_EXTENSIONS = new Set<string>(SUPPORTED_JXL_EXTENSIONS);

const BACKEND_PREVIEW_EXTENSIONS = new Set<string>([
    ...SUPPORTED_HEIC_EXTENSIONS,
    ...SUPPORTED_RAW_EXTENSIONS,
    ...SUPPORTED_JXL_EXTENSIONS,
]);

export const FILE_ACCEPT_FILTER = [
    'image/*',
    'video/*',
    '.heic',
    '.heif',
    '.hif',
    ...SUPPORTED_RAW_EXTENSIONS.map((ext) => `.${ext}`),
    ...SUPPORTED_VIDEO_EXTENSIONS.map((ext) => `.${ext}`),
    ...SUPPORTED_JXL_EXTENSIONS.map((ext) => `.${ext}`),
].join(',');

// Experiment: with `image/*` in accept, iOS Safari converts HEIC to JPEG while handing files over, which
// is slow for big selections. Listing image types explicitly may keep the originals instead (they then take
// the in-browser HEIC path). Off by default; turn on with ?pickerOriginals=1, off with ?pickerOriginals=0.
const PICKER_ORIGINALS_KEY = 'keepsake.pickerOriginals';
const EXPLICIT_IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/heic', 'image/heif', 'image/webp', 'image/tiff', 'image/gif', 'image/avif', 'image/jxl'];
export const uploadPickerAccept = (): string => {
    try {
        const param = new URLSearchParams(window.location.search).get('pickerOriginals');
        if (param === '1') window.localStorage.setItem(PICKER_ORIGINALS_KEY, '1');
        else if (param === '0') window.localStorage.removeItem(PICKER_ORIGINALS_KEY);
        if (window.localStorage.getItem(PICKER_ORIGINALS_KEY) === '1') {
            return FILE_ACCEPT_FILTER.replace('image/*', EXPLICIT_IMAGE_TYPES.join(','));
        }
    } catch {
        // Storage or location unavailable: use the default list.
    }
    return FILE_ACCEPT_FILTER;
};

export type MediaKind = 'RAW' | 'JPEG' | 'VIDEO';

export const getFileExtension = (filename: string): string => {
    const match = /\.([^.]+)$/.exec(filename || '');
    return match ? match[1].toLowerCase() : '';
};

export const isUploadableFilename = (filename: string): boolean => UPLOADABLE_EXTENSIONS.has(getFileExtension(filename));

export const isRawFilename = (filename: string): boolean => RAW_EXTENSIONS.has(getFileExtension(filename));

export const isVideoFilename = (filename: string): boolean => VIDEO_EXTENSIONS.has(getFileExtension(filename));

export const isHeicFilename = (filename: string): boolean => HEIC_EXTENSIONS.has(getFileExtension(filename));

export const isJxlFilename = (filename: string): boolean => JXL_EXTENSIONS.has(getFileExtension(filename));

export const requiresBackendPreview = (filename: string): boolean => (
    BACKEND_PREVIEW_EXTENSIONS.has(getFileExtension(filename))
);

// A forced re-run of preview/thumbnail exists to replace a bad stored
// preview/thumbnail blob (e.g. Tools > Force re-run after a RAW-preview bug
// fix). Fetching "the current converted preview" mid-force-rerun fetches
// exactly the bad blob being replaced -- in 'both' processing mode, that
// fetch+resubmit finishes before ipworker's real (slower) regeneration, so it
// re-locks the step to 'done' with the identical bad bytes and silently
// discards the real fix. Skip that fetch whenever this pass is force-running
// preview or thumbnail, so the real backend result is free to win.
export const shouldSkipConvertedRawPreview = (
    force: boolean,
    effectiveSteps: Set<string> | null,
): boolean => (
    force && (!effectiveSteps || effectiveSteps.has('preview') || effectiveSteps.has('thumbnail'))
);

export const getMediaKind = (filename: string): MediaKind => {
    if (isVideoFilename(filename)) {
        return 'VIDEO';
    }
    return isRawFilename(filename) ? 'RAW' : 'JPEG';
};
