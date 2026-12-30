import {describe, expect, it} from 'vitest';
import {clearJpegOrientation} from './jpegOrientation';

const jpegWithOrientation = (orientation: number, littleEndian: boolean) => {
    const tiff = new Uint8Array(8 + 2 + 12 + 4);
    const view = new DataView(tiff.buffer);
    tiff.set(littleEndian ? [0x49, 0x49] : [0x4d, 0x4d]);
    view.setUint16(2, 42, littleEndian);
    view.setUint32(4, 8, littleEndian);
    view.setUint16(8, 1, littleEndian);
    view.setUint16(10, 0x0112, littleEndian);
    view.setUint16(12, 3, littleEndian);
    view.setUint32(14, 1, littleEndian);
    view.setUint16(18, orientation, littleEndian);
    const body = new Uint8Array([0x45, 0x78, 0x69, 0x66, 0, 0, ...Array.from(tiff)]);
    const segment = new Uint8Array(4 + body.length);
    segment.set([0xff, 0xe1, (body.length + 2) >> 8, (body.length + 2) & 0xff]);
    segment.set(body, 4);
    return new Uint8Array([0xff, 0xd8, ...Array.from(segment), 0xff, 0xda, 0, 2, 0xff, 0xd9]);
};

describe('clearJpegOrientation', () => {
    it.each([[8, true], [6, false], [3, true]])('reads orientation %i and rewrites it to 1 without touching the input', (orientation, littleEndian) => {
        const source = jpegWithOrientation(orientation, littleEndian);
        const original = source.slice();
        const first = clearJpegOrientation(source);
        expect(first.orientation).toBe(orientation);
        expect(source).toEqual(original);
        expect(clearJpegOrientation(first.bytes).orientation).toBe(1);
    });

    it('reports 0 for JPEGs without an Exif orientation and for non-JPEG data', () => {
        expect(clearJpegOrientation(new Uint8Array([0xff, 0xd8, 0xff, 0xda, 0, 2, 0xff, 0xd9])).orientation).toBe(0);
        expect(clearJpegOrientation(new Uint8Array([1, 2, 3, 4, 5])).orientation).toBe(0);
    });

    it('does not read past a truncated Exif segment', () => {
        const truncated = jpegWithOrientation(6, true).slice(0, 20);
        expect(clearJpegOrientation(truncated).orientation).toBe(0);
    });
});
