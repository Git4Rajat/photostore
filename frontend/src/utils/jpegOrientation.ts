// Browsers differ on whether createImageBitmap applies a JPEG's EXIF Orientation (the legacy
// `imageOrientation: 'none'` is treated as "from-image" by current Chrome/Edge). Rewriting the tag to 1
// ("normal") in a copy of the bytes makes the decoded bitmap always carry the stored pixel layout, so the
// caller can apply one explicit rotation without risking a second, browser-applied one.
const EXIF_ORIENTATION_TAG = 0x0112;

// Returns a copy of `jpeg` whose APP1 Exif Orientation is 1, and the tag's original value (0 when absent).
export function clearJpegOrientation(jpeg: Uint8Array): {bytes: Uint8Array; orientation: number} {
    const bytes = jpeg.slice();
    if (bytes.length < 4 || bytes[0] !== 0xff || bytes[1] !== 0xd8) return {bytes, orientation: 0};
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let offset = 2;
    while (offset + 4 <= bytes.length && bytes[offset] === 0xff) {
        const marker = bytes[offset + 1];
        if (marker === 0xff) { offset += 1; continue; }
        if (marker === 0xda || marker === 0xd9) break;
        const length = view.getUint16(offset + 2);
        const segment = offset + 4;
        const exifStart = segment + 6;
        if (marker === 0xe1 && length >= 8 && segment + length - 2 <= bytes.length
            && bytes[segment] === 0x45 && bytes[segment + 1] === 0x78 && bytes[segment + 2] === 0x69 && bytes[segment + 3] === 0x66
            && bytes[segment + 4] === 0 && bytes[segment + 5] === 0) {
            const littleEndian = bytes[exifStart] === 0x49;
            if (!littleEndian && bytes[exifStart] !== 0x4d) return {bytes, orientation: 0};
            const end = segment + length - 2;
            if (exifStart + 8 > end) return {bytes, orientation: 0};
            const ifd = exifStart + view.getUint32(exifStart + 4, littleEndian);
            if (ifd + 2 > end) return {bytes, orientation: 0};
            const count = view.getUint16(ifd, littleEndian);
            for (let index = 0; index < count; index += 1) {
                const entry = ifd + 2 + index * 12;
                if (entry + 12 > end) break;
                if (view.getUint16(entry, littleEndian) !== EXIF_ORIENTATION_TAG) continue;
                const orientation = view.getUint16(entry + 8, littleEndian);
                view.setUint16(entry + 8, 1, littleEndian);
                return {bytes, orientation};
            }
            return {bytes, orientation: 0};
        }
        offset = segment + length - 2;
    }
    return {bytes, orientation: 0};
}
