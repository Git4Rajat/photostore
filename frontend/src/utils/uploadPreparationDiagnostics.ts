export const PREPARATION_ASSETS = ['preview', 'thumbnail', 'metadata'] as const;
export type PreparationAsset = typeof PREPARATION_ASSETS[number];
export interface AssetPreparationDiagnostic {
    target: boolean;
    generation: 'not_attempted' | 'generated' | 'failed' | 'skipped';
    generationReason?: string;
    generationMs?: number;
    bytes?: number;
    passthrough?: boolean;
    upload: 'not_attempted' | 'uploaded' | 'failed' | 'aborted';
    uploadReason?: string;
    uploadMs?: number;
    queueMs?: number;
    httpStatus?: number;
    attempts?: number;
    runtime?: 'embedded_video_jpeg' | 'webcodecs_video' | 'native_video' | 'ffmpeg_wasm' | 'mediainfo_wasm';
    readBytes?: number;
    readCalls?: number;
}
// Coarse, enumerated device class so receipts can separate phones/tablets from desktops.
export interface PreparationDevice {
    platform: 'ios' | 'ipados' | 'android' | 'desktop' | 'other';
    browser: 'safari' | 'chrome' | 'firefox' | 'edge' | 'other';
    constrained: boolean;
    cores?: number;
    memoryGb?: number;
    profile: 'base' | 'fast';
    decoders: number;
}
export const preparationDevice = (constrained: boolean, limits: {decoders: number; admission: number}): PreparationDevice | undefined => {
    if (typeof navigator === 'undefined') return undefined;
    const ua = navigator.userAgent || '';
    const nav = navigator as Navigator & {deviceMemory?: number};
    const platform = /iPhone|iPod/.test(ua) ? 'ios'
        : /iPad/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1) ? 'ipados'
        : /Android/.test(ua) ? 'android' : /Windows|Macintosh|Linux|CrOS/.test(ua) ? 'desktop' : 'other';
    const browser = /EdgiOS|EdgA|Edg\//.test(ua) ? 'edge' : /CriOS|Chrome\//.test(ua) ? 'chrome' : /FxiOS|Firefox\//.test(ua) ? 'firefox'
        : /Safari\//.test(ua) ? 'safari' : 'other';
    const cores = navigator.hardwareConcurrency > 0 ? Math.min(navigator.hardwareConcurrency, 256) : undefined;
    return {platform, browser, constrained, cores, memoryGb: typeof nav.deviceMemory === 'number' ? nav.deviceMemory : undefined,
        profile: limits.admission > 5 ? 'fast' : 'base', decoders: limits.decoders};
};

export interface UploadPreparationReport {
    version: 1;
    device?: PreparationDevice;
    elapsedMs: number;
    admissionMs?: number;
    reason?: string;
    assets: Record<PreparationAsset, AssetPreparationDiagnostic>;
}

// Never forward raw exception messages, URLs, EXIF values or file contents.
export function preparationFailureReason(error: unknown): string {
    const message = String(error instanceof Error ? error.message : error).toLowerCase();
    if (message.includes('video metadata unsupported')) return 'video_metadata_unsupported';
    if (message.includes('video decode unsupported') || message.includes('video mount unsupported')) return 'video_decode_unsupported';
    if (message.includes('video metadata reference')) return 'metadata_reference';
    if (message.includes('resource guard') || message.includes('byte limit') || message.includes('sensor exceeds')) return 'resource_limit';
    if (message.includes('unsupported file format') || message.includes('not raw file')) return 'unsupported_raw';
    if (message.includes('budget') || message.includes('packet limit') || message.includes('manifest limit')) return 'metadata_budget';
    if (message.includes('unsupported container') || message.includes('unsupported tiff')) return 'metadata_unsupported';
    if (message.includes('out-of-bounds') || message.includes('short read')) return 'metadata_reference';
    if (message.includes('traversal') || message.includes('ifd') || message.includes('ciff') || message.includes('jpeg')
        || message.includes('bmff') || message.includes('ctmd') || message.includes('x3f') || message.includes('png')) return 'metadata_structure';
    return 'generation_failed';
}
