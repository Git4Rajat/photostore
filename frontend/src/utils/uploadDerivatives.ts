import {extractRanges} from './metadataRanges';

export const UPLOAD_PREVIEW_MAX_EDGE = 2048;
export const UPLOAD_PREVIEW_MAX_BYTES = 1_500_000;
export const UPLOAD_THUMBNAIL_MAX_EDGE = 120;
export const UPLOAD_THUMBNAIL_MAX_BYTES = 512_000;
// Mirrors backend image_utils GRID_SHORT_EDGE / GRID_MAX_LONG_EDGE / GRID_QUALITY: the sharp tile the photo grid
// lists next to the thumbnail. Backend verification (grid_images.BROWSER_TILE_MAX_BYTES) rejects anything larger.
export const UPLOAD_GRID_SHORT_EDGE = 400;
export const UPLOAD_GRID_MAX_LONG_EDGE = 800;
export const UPLOAD_GRID_QUALITY = 0.72;
export const UPLOAD_GRID_MAX_BYTES = 150_000;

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
    const result = await encodeUploadDerivative(source, UPLOAD_THUMBNAIL_MAX_EDGE, 0.65);
    if (result.blob.size > UPLOAD_THUMBNAIL_MAX_BYTES) throw new Error('Thumbnail exceeds byte cap');
    return result;
}

// Same geometry as backend create_grid_image_data: short edge 400, long edge capped at 800, never upscaled. The
// source is already EXIF-oriented (native decode or the canvas), and the user's rotation stays CSS in the grid.
export const uploadGridTileSize = (width: number, height: number) => {
    if (![width, height].every(value => Number.isFinite(value) && value > 0)) throw new Error('Invalid image dimensions');
    const scale = Math.min(1, UPLOAD_GRID_SHORT_EDGE / Math.min(width, height), UPLOAD_GRID_MAX_LONG_EDGE / Math.max(width, height));
    return {width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale))};
};

export async function generateUploadGridTile(source: Source): Promise<UploadDerivative> {
    const target = uploadGridTileSize(source.width, source.height);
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
    const blob = await (canvas as OffscreenCanvas & {
        convertToBlob(options: {type: string; quality: number}): Promise<Blob>;
    }).convertToBlob({type: 'image/webp', quality: UPLOAD_GRID_QUALITY});
    // Safari cannot encode WebP and silently returns PNG: no tile then, and the server job makes it.
    if (blob.type !== 'image/webp' || blob.size === 0 || blob.size > UPLOAD_GRID_MAX_BYTES) throw new Error('Grid tile unavailable');
    return {blob, width: target.width, height: target.height, quality: UPLOAD_GRID_QUALITY};
}

export function validUploadGridTile(value: unknown): value is UploadDerivative {
    const item = value as UploadDerivative | undefined;
    return !!item && item.blob instanceof Blob && item.blob.type === 'image/webp'
        && item.blob.size > 0 && item.blob.size <= UPLOAD_GRID_MAX_BYTES
        && Number.isInteger(item.width) && Number.isInteger(item.height) && item.width > 0 && item.height > 0
        && Math.min(item.width, item.height) <= UPLOAD_GRID_SHORT_EDGE && Math.max(item.width, item.height) <= UPLOAD_GRID_MAX_LONG_EDGE;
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
