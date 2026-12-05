import type { CSSProperties } from 'react';

// How a square photo tile shows its thumbnail. The thumbnail slot holds the sharp 400 px tile
// (see uploadDerivatives.ts generateUploadTile), so one image serves every zoom level.
// Dependency-free so the shared-album page, which also ships in the slim static-album bundle,
// can use it without the app's media services.

export interface TileImage {
    src: string;
    style?: CSSProperties;
}

const normRot = (value?: number) => { const r = Number(value || 0) % 360; return r < 0 ? r + 360 : r; };
const rotateStyle = (degrees: number): CSSProperties | undefined => (degrees ? { transform: `rotate(${degrees}deg)` } : undefined);

/** The turn a tile needs: only what the user rotated beyond the rotation baked into its thumbnail. */
export const thumbnailTileStyle = (rotation?: number, thumbnailRotation?: number): CSSProperties | undefined => (
    rotateStyle(normRot(normRot(rotation) - normRot(thumbnailRotation)))
);

/** What a tile's <img> shows: the thumbnail, turned by the user's rotation beyond its baked one. */
export const composeTileImage = (
    thumbSrc: string | undefined, rotation?: number, thumbnailRotation?: number,
): TileImage | null => (thumbSrc ? { src: thumbSrc, style: thumbnailTileStyle(rotation, thumbnailRotation) } : null);
