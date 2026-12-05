import {extractRanges} from './metadataRanges';

export const UPLOAD_PREVIEW_MAX_EDGE = 2048;
export const UPLOAD_PREVIEW_MAX_BYTES = 1_500_000;
// The thumbnail slot holds the 120 px thumbnail, or the 400 px tile when the server offers it (tileThumbnail).
// MAX_EDGE is what a valid slot image may measure; UPLOAD_THUMBNAIL_EDGE is the small one drawn by default.
export const UPLOAD_THUMBNAIL_EDGE = 120;
export const UPLOAD_THUMBNAIL_MAX_EDGE = 800;
export const UPLOAD_THUMBNAIL_MAX_BYTES = 512_000;
// The tile: short edge 400, long edge capped at 800, never upscaled (what the grid's tiles need at 2x).
export const UPLOAD_TILE_SHORT_EDGE = 400;
export const UPLOAD_TILE_MAX_LONG_EDGE = 800;
export const UPLOAD_TILE_MAX_BYTES = 150_000;

type Source = (ImageBitmap | OffscreenCanvas);
export interface UploadDerivative {
    blob: Blob;
    width: number;
    height: number;
    quality: number | null;
    passthrough?: boolean;
}

export const uploadDerivativeSize = (width: number, height: number, edge: number) => {
    if (![width, height, edge].every(value => Number.isFinite(value) && value > 0)) {
        throw new Error('Invalid image dimensions');
    }
    const scale = Math.min(1, edge / Math.max(width, height));
    return {width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale))};
};

async function encodeUploadDerivative(source: Source, edge: number, quality: number): Promise<UploadDerivative> {
    const {width, height} = uploadDerivativeSize(source.width, source.height, edge);
    const canvas = new OffscreenCanvas(width, height) as OffscreenCanvas & {
        convertToBlob(options: {type: string; quality: number}): Promise<Blob>;
    };
    const context = canvas.getContext('2d') as OffscreenCanvasRenderingContext2D | null;
    if (!context) throw new Error('Canvas context unavailable');
    context.imageSmoothingEnabled = true;
    context.imageSmoothingQuality = 'high';
    context.drawImage(source, 0, 0, width, height);
    const blob = await canvas.convertToBlob({type: 'image/jpeg', quality});
    if (blob.type !== 'image/jpeg' || blob.size === 0) throw new Error('JPEG encoder unavailable');
    return {blob, width, height, quality};
}

export async function generateUploadPreview(source: Source): Promise<UploadDerivative> {
    let edge = UPLOAD_PREVIEW_MAX_EDGE;
    for (let shrink = 0; shrink < 12; shrink++) {
        for (const quality of [0.9, 0.82, 0.74, 0.66, 0.58]) {
            const result = await encodeUploadDerivative(source, edge, quality);
            if (result.blob.size <= UPLOAD_PREVIEW_MAX_BYTES) return result;
        }
        edge = Math.max(1, Math.floor(edge * 0.8));
    }
    throw new Error('Preview cannot meet strict byte cap');
}

export async function generateUploadThumbnail(source: Source): Promise<UploadDerivative> {
    const result = await encodeUploadDerivative(source, UPLOAD_THUMBNAIL_EDGE, 0.65);
    if (result.blob.size > UPLOAD_THUMBNAIL_MAX_BYTES) throw new Error('Thumbnail exceeds byte cap');
    return result;
}

export const uploadTileSize = (width: number, height: number) => {
    if (![width, height].every(value => Number.isFinite(value) && value > 0)) throw new Error('Invalid image dimensions');
    const scale = Math.min(1, UPLOAD_TILE_SHORT_EDGE / Math.min(width, height), UPLOAD_TILE_MAX_LONG_EDGE / Math.max(width, height));
    return {width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale))};
};

// The thumbnail slot's sharp variant: a JPEG, which every browser can encode. The source is already EXIF-oriented
// (native decode or the canvas); the user's rotation stays CSS in the grid.
export async function generateUploadTile(source: Source): Promise<UploadDerivative> {
    const target = uploadTileSize(source.width, source.height);
    const make = (width: number, height: number) => {
        const canvas = new OffscreenCanvas(width, height);
        const context = canvas.getContext('2d') as OffscreenCanvasRenderingContext2D | null;
        if (!context) throw new Error('Canvas context unavailable');
        context.imageSmoothingEnabled = true;
        context.imageSmoothingQuality = 'high';
        return {canvas, context};
    };
    // Halve towards the target so a 12 MP source is not averaged from a single 20x draw.
    let current: Source = source;
    while (current.width / 2 >= target.width * 1.5 && current.height / 2 >= target.height * 1.5) {
        const {canvas, context} = make(Math.round(current.width / 2), Math.round(current.height / 2));
        context.drawImage(current, 0, 0, canvas.width, canvas.height);
        current = canvas;
    }
    const {canvas, context} = make(target.width, target.height);
    context.drawImage(current, 0, 0, target.width, target.height);
    for (const quality of [0.72, 0.62, 0.5]) {
        const blob = await (canvas as OffscreenCanvas & {
            convertToBlob(options: {type: string; quality: number}): Promise<Blob>;
        }).convertToBlob({type: 'image/jpeg', quality});
        if (blob.type !== 'image/jpeg' || blob.size === 0) throw new Error('JPEG encoder unavailable');
        if (blob.size <= UPLOAD_TILE_MAX_BYTES) return {blob, width: target.width, height: target.height, quality};
    }
    throw new Error('Tile exceeds byte cap');
}

// The tile when asked for, else the small thumbnail; a failed tile never fails the upload (same slot, same checks).
export async function generateUploadSlotThumbnail(source: Source, tile: boolean): Promise<UploadDerivative> {
    return tile ? generateUploadTile(source).catch(() => generateUploadThumbnail(source)) : generateUploadThumbnail(source);
}

// Call only after native decoding; dimensions must match that decoded image.
export async function eligibleUploadJpeg(source: Blob, width: number, height: number): Promise<boolean> {
    if (![width, height].every(value => Number.isInteger(value) && value > 0)
        || source.size === 0 || source.size > UPLOAD_PREVIEW_MAX_BYTES || Math.max(width, height) > UPLOAD_PREVIEW_MAX_EDGE) return false;
    try {
        const signature = new Uint8Array(await source.slice(0, 2).arrayBuffer());
        if (signature[0] !== 255 || signature[1] !== 216) return false;
        const {jpegPassthrough} = await extractRanges(source);
        return !!jpegPassthrough && jpegPassthrough.width === width && jpegPassthrough.height === height;
    } catch {
        // An optimization must not turn metadata uncertainty into upload failure.
        return false;
    }
}

export function validUploadDerivative(value: unknown, edge: number, bytes: number): value is UploadDerivative {
    const item = value as UploadDerivative | undefined;
    return !!item && item.blob instanceof Blob && item.blob.type === 'image/jpeg'
        && item.blob.size > 0 && item.blob.size <= bytes
        && Number.isInteger(item.width) && Number.isInteger(item.height)
        && item.width > 0 && item.height > 0 && Math.max(item.width, item.height) <= edge;
}
