import { describe, expect, it } from 'vitest';
import { composeTileImage, thumbnailTileStyle } from './tileImage';

describe('composeTileImage', () => {
    it('shows the thumbnail, turned only by what was rotated beyond its baked turn', () => {
        expect(composeTileImage('t.jpg', 90, 90)).toEqual({ src: 't.jpg', style: undefined });
        expect(composeTileImage('t.jpg', 180, 90)).toEqual({ src: 't.jpg', style: { transform: 'rotate(90deg)' } });
        expect(composeTileImage('t.jpg', -90)).toEqual({ src: 't.jpg', style: { transform: 'rotate(270deg)' } });
    });

    it('has no image without a thumbnail', () => {
        expect(composeTileImage(undefined)).toBeNull();
    });

    it('turns a thumbnail by only what was rotated beyond its baked turn', () => {
        expect(thumbnailTileStyle(0, 270)).toEqual({ transform: 'rotate(90deg)' });
        expect(thumbnailTileStyle(90, 90)).toBeUndefined();
    });
});
