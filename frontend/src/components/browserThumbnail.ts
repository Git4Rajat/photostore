import { isHeicFilename } from '../utils/photoDisplay';

// Small canvas helpers the upload UI still uses on the device: a 120 px poster
// thumbnail (failed-file previews in the upload dock). No model of any kind
// runs here; every AI step (OCR, faces, tags) is server-side only.
const CLIENT_BROWSER_STEP_BUDGET_MS = 10000;
const CLIENT_THUMBNAIL_SIZE = 120;
const CANVAS_2D_READBACK_OPTIONS: CanvasRenderingContext2DSettings = { willReadFrequently: true };

const getCanvasReadbackContext = (canvas: HTMLCanvasElement): CanvasRenderingContext2D | null => (
    canvas.getContext('2d', CANVAS_2D_READBACK_OPTIONS)
);

const blobToDataUrl = (blob: Blob): Promise<string> => new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error || new Error('Failed to read blob.'));
    reader.readAsDataURL(blob);
});

const normalizeQuarterTurnRotation = (value: unknown): 0 | 90 | 180 | 270 => {
    const rotation = Number(value || 0);
    if (!Number.isFinite(rotation)) {
        return 0;
    }
    const normalized = ((Math.round(rotation / 90) % 4) + 4) % 4;
    return (normalized * 90) as 0 | 90 | 180 | 270;
};

const rotateCanvasByQuarterTurns = (sourceCanvas: HTMLCanvasElement, rotationDegrees: number): HTMLCanvasElement => {
    const rotation = normalizeQuarterTurnRotation(rotationDegrees);
    if (!rotation) {
        return sourceCanvas;
    }
    const canvas = document.createElement('canvas');
    const sourceWidth = sourceCanvas.width;
    const sourceHeight = sourceCanvas.height;
    canvas.width = rotation === 90 || rotation === 270 ? sourceHeight : sourceWidth;
    canvas.height = rotation === 90 || rotation === 270 ? sourceWidth : sourceHeight;
    const context = getCanvasReadbackContext(canvas);
    if (!context) {
        return sourceCanvas;
    }
    switch (rotation) {
        case 90:
            context.transform(0, 1, -1, 0, sourceHeight, 0);
            break;
        case 180:
            context.transform(-1, 0, 0, -1, sourceWidth, sourceHeight);
            break;
        case 270:
            context.transform(0, -1, 1, 0, 0, sourceWidth);
            break;
        default:
            break;
    }
    context.drawImage(sourceCanvas, 0, 0);
    return canvas;
};

const createHeicDecodeWorker = () => new Worker(new URL('../workers/heicDecodeWorker.ts', import.meta.url), { type: 'module' });

// Chrome/Firefox have no native HEIC decoder, so createImageBitmap throws for
// every HEIC file -- decode it ourselves via a WASM build of libheif, run in a
// worker so a multi-megapixel iPhone photo doesn't block the main thread. This
// is only reached as a fallback (see createOrientedImageCanvas below), so
// browsers with native HEIC support (some Safari builds) never pay this cost.
const decodeHeicToCanvas = (source: Blob): Promise<HTMLCanvasElement> => new Promise((resolve, reject) => {
    let settled = false;
    const worker = createHeicDecodeWorker();
    const requestId = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const finish = (err?: unknown, canvas?: HTMLCanvasElement) => {
        if (settled) {
            return;
        }
        settled = true;
        if (timer !== undefined) {
            window.clearTimeout(timer);
        }
        worker.terminate();
        if (err) {
            reject(err);
        } else if (canvas) {
            resolve(canvas);
        }
    };
    const timer = window.setTimeout(() => finish(new Error('heic_decode_timeout')), CLIENT_BROWSER_STEP_BUDGET_MS);
    worker.onmessage = (event) => {
        const data = event.data || {};
        if (data.type !== 'heic-decode-result' || data.requestId !== requestId) {
            return;
        }
        if (data.ok !== true) {
            finish(new Error(String(data.reason || 'heic_decode_failed')));
            return;
        }
        try {
            const canvas = document.createElement('canvas');
            canvas.width = Math.max(1, data.width);
            canvas.height = Math.max(1, data.height);
            const context = getCanvasReadbackContext(canvas);
            if (!context) {
                finish(new Error('heic_canvas_unavailable'));
                return;
            }
            context.putImageData(new ImageData(new Uint8ClampedArray(data.buffer), data.width, data.height), 0, 0);
            finish(undefined, canvas);
        } catch (err) {
            finish(err);
        }
    };
    worker.onerror = (event) => {
        finish(new Error(event.message || (event as ErrorEvent).error?.message || 'heic_decode_failed'));
    };
    source.arrayBuffer()
        .then((buffer) => {
            worker.postMessage({ type: 'heic-decode', requestId, buffer }, [buffer]);
        })
        .catch((err) => finish(err));
});

const createOrientedImageCanvas = async (source: Blob | File): Promise<HTMLCanvasElement> => {
    // This used to request imageOrientation: 'none' to get raw pixels and then
    // re-apply that correction itself via a canvas transform matrix keyed on
    // the parsed Orientation value — but some browsers silently ignore 'none'
    // and hand back an already-oriented bitmap regardless, which made the
    // manual re-apply double-rotate portrait photos. Fixed at the time by
    // dropping the option entirely and trusting the browser's own default —
    // which was wrong in the other direction: per the WHATWG spec (and
    // confirmed live, 2026-08-01), the actual default is 'none' (raw pixels,
    // EXIF ignored), not 'from-image'. That silently broke every photo whose
    // EXIF Orientation needs real correction (e.g. 8/90°-rotated) while
    // masking the bug for Orientation=1 photos (no correction needed either
    // way) — face detection ran on sideways images and found nothing.
    // Explicitly requesting 'from-image' (rather than omitting the option, or
    // requesting 'none' and re-deriving it ourselves) is the one setting that
    // avoids both failure modes at once.
    // 'from-image' is a valid runtime value (WHATWG spec / all current
    // browsers) but TypeScript's DOM lib only types ImageOrientation as
    // 'none' | 'flipY' (a known lib gap, e.g. microsoft/TypeScript#53053) —
    // the cast below is for the stale type definition, not a real type error.
    try {
        const bitmap = await createImageBitmap(source, { imageOrientation: 'from-image', colorSpaceConversion: 'default' } as unknown as ImageBitmapOptions);
        try {
            const canvas = document.createElement('canvas');
            canvas.width = Math.max(1, bitmap.width);
            canvas.height = Math.max(1, bitmap.height);
            const context = getCanvasReadbackContext(canvas);
            if (context) {
                context.drawImage(bitmap, 0, 0);
            }
            return canvas;
        } finally {
            bitmap.close?.();
        }
    } catch (err) {
        if (!(source instanceof File) || !isHeicFilename(source.name)) {
            throw err;
        }
        return decodeHeicToCanvas(source);
    }
};

export const createBrowserThumbnail = async (source: Blob | File, rotationDegrees = 0): Promise<{ dataUrl: string; width: number; height: number; rotationDegrees: number } | null> => {
    if (typeof createImageBitmap !== 'function') {
        return null;
    }
    const orientedCanvas = await createOrientedImageCanvas(source);
    const sourceCanvas = rotateCanvasByQuarterTurns(orientedCanvas, rotationDegrees);
    const appliedRotation = normalizeQuarterTurnRotation(rotationDegrees);
    const scale = Math.min(CLIENT_THUMBNAIL_SIZE / sourceCanvas.width, CLIENT_THUMBNAIL_SIZE / sourceCanvas.height, 1);
    const width = Math.max(1, Math.round(sourceCanvas.width * scale));
    const height = Math.max(1, Math.round(sourceCanvas.height * scale));
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext('2d', { colorSpace: 'srgb' });
    if (!ctx) {
        return null;
    }
    ctx.drawImage(sourceCanvas, 0, 0, width, height);
    const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.65));
    if (!blob) {
        return null;
    }
    return { dataUrl: await blobToDataUrl(blob), width, height, rotationDegrees: appliedRotation };
};
