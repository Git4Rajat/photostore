import {Blob as NodeBlob} from 'node:buffer';
import {
    eligibleUploadJpeg, generateUploadGridTile, generateUploadPreview, uploadGridTileSize, validUploadGridTile, generateUploadThumbnail, uploadDerivativeSize,
    validUploadDerivative, UPLOAD_PREVIEW_MAX_BYTES,
} from './uploadDerivatives';

let encodes: Array<{width: number; height: number; quality?: number}>;
let encoder: (width: number, height: number, quality?: number) => Blob;

beforeEach(() => {
    encodes = [];
    vi.stubGlobal('Blob', NodeBlob);
    encoder = () => new Blob(['jpeg'], {type: 'image/jpeg'});
    vi.stubGlobal('OffscreenCanvas', class {
        constructor(public width: number, public height: number) {}
        getContext() { return {drawImage: vi.fn()}; }
        async convertToBlob({quality}: {quality?: number}) {
            encodes.push({width: this.width, height: this.height, quality});
            return encoder(this.width, this.height, quality);
        }
    });
});
afterEach(() => vi.unstubAllGlobals());

test('bounds dimensions without upscaling', () => {
    expect(uploadDerivativeSize(6000, 4000, 2048)).toEqual({width: 2048, height: 1365});
    expect(uploadDerivativeSize(4000, 6000, 2048)).toEqual({width: 1365, height: 2048});
    expect(uploadDerivativeSize(40, 20, 2048)).toEqual({width: 40, height: 20});
    expect(() => uploadDerivativeSize(Infinity, 20, 2048)).toThrow();
    expect(() => uploadDerivativeSize(0, 20, 2048)).toThrow();
});

test('reduces JPEG quality to meet the strict decimal byte cap', async () => {
    encoder = (_, __, quality) => new Blob([new Uint8Array(quality === .9 ? 1_500_001 : 1_500_000)], {type: 'image/jpeg'});
    const result = await generateUploadPreview({width: 6000, height: 4000} as OffscreenCanvas);
    expect(result.blob.size).toBe(UPLOAD_PREVIEW_MAX_BYTES);
    expect(result.quality).toBe(.82);
    expect(encodes).toHaveLength(2);
});

test('reduces pixels when the quality ladder cannot meet the cap', async () => {
    encoder = width => new Blob([new Uint8Array(width === 2048 ? 1_500_001 : 20)], {type: 'image/jpeg'});
    const result = await generateUploadPreview({width: 6000, height: 4000} as OffscreenCanvas);
    expect(result.width).toBe(1638);
    expect(encodes).toHaveLength(6);
});

test('fails rather than returning an oversized preview', async () => {
    encoder = () => new Blob([new Uint8Array(1_500_001)], {type: 'image/jpeg'});
    await expect(generateUploadPreview({width: 6000, height: 4000} as OffscreenCanvas)).rejects.toThrow('strict byte cap');
    expect(encodes).toHaveLength(60);
});

test('generates a bounded thumbnail', async () => {
    const result = await generateUploadThumbnail({width: 6000, height: 4000} as OffscreenCanvas);
    expect([result.width, result.height, result.quality]).toEqual([120, 80, .65]);
});

const jpegFixture = (options: {after?: number[]; before?: number[]; progressive?: boolean; components?: number; thumbnail?: boolean} = {}) => {
    const bytes = [255, 216];
    const segment = (marker: number, body: number[]) => bytes.push(255, marker, (body.length + 2) >> 8, (body.length + 2) & 255, ...body);
    segment(0xe0, [74,70,73,70,0,1,1,0,0,1,0,1,...(options.thumbnail ? [1,1,255,0,0] : [0,0])]);
    bytes.push(...(options.before || []));
    const components = options.components || 3;
    segment(options.progressive ? 0xc2 : 0xc0, [8,0,100,0,200,components,
        ...Array.from({length: components}, (_, i) => [i+1,17,0]).flat()]);
    segment(0xda, [1,1,0,0,63,0]);
    bytes.push(33,255,0,33,255,208,33,...(options.after || []),255,217);
    return new Blob([new Uint8Array(bytes)], {type: 'image/png'});
};

test('JPEG pass-through requires complete metadata-free structure, not filename or MIME', async () => {
    expect(await eligibleUploadJpeg(jpegFixture(), 200, 100)).toBe(true);
    expect(await eligibleUploadJpeg(jpegFixture({progressive: true}), 200, 100)).toBe(true);
    expect(await eligibleUploadJpeg(jpegFixture({components: 1}), 200, 100)).toBe(true);
    expect(await eligibleUploadJpeg(jpegFixture({components: 4}), 200, 100)).toBe(false);
    expect(await eligibleUploadJpeg(jpegFixture({thumbnail: true}), 200, 100)).toBe(false);
    expect(await eligibleUploadJpeg(new Blob([new Uint8Array([255, 216, 1])]), 200, 100)).toBe(false);
    expect(await eligibleUploadJpeg(new Blob(['png'], {type: 'image/jpeg'}), 200, 100)).toBe(false);
    expect(await eligibleUploadJpeg(jpegFixture(), 100, 200)).toBe(false);
    expect(await eligibleUploadJpeg(new Blob([new Uint8Array([255, 216])]), 2049, 100)).toBe(false);
    expect(await eligibleUploadJpeg(new Blob([new Uint8Array(1_500_001)]), 200, 100)).toBe(false);
});

test.each([0xe1, 0xe2, 0xee, 0xfe])('metadata marker %s before or after scans disables pass-through', async marker => {
    const segment = [255,marker,0,4,1,1];
    expect(await eligibleUploadJpeg(jpegFixture({before: segment}), 200, 100)).toBe(false);
    expect(await eligibleUploadJpeg(jpegFixture({after: segment}), 200, 100)).toBe(false);
});

test('malformed trailers and read failures fall back to canvas generation', async () => {
    const source = jpegFixture();
    expect(await eligibleUploadJpeg(new Blob([source, 'trailer']), 200, 100)).toBe(false);
    expect(await eligibleUploadJpeg(source.slice(0, -2), 200, 100)).toBe(false);
    const unreadable = {size: 40, slice: () => { throw new Error('read failed'); }} as unknown as Blob;
    expect(await eligibleUploadJpeg(unreadable, 200, 100)).toBe(false);
});

test('validates worker results before accepting a derivative', () => {
    const value = {blob: new Blob(['jpeg'], {type: 'image/jpeg'}), width: 2048, height: 100, quality: .9};
    expect(validUploadDerivative(value, 2048, 1_500_000)).toBe(true);
    expect(validUploadDerivative({...value, width: 2049}, 2048, 1_500_000)).toBe(false);
    expect(validUploadDerivative({...value, height: 1.5}, 2048, 1_500_000)).toBe(false);
    expect(validUploadDerivative({...value, blob: new Blob([])}, 2048, 1_500_000)).toBe(false);
});

test('grid tile geometry matches the server: short edge 400, long edge capped at 800, never upscaled', () => {
    expect(uploadGridTileSize(6000, 4000)).toEqual({width: 600, height: 400});
    expect(uploadGridTileSize(4000, 6000)).toEqual({width: 400, height: 600});
    expect(uploadGridTileSize(10000, 1000)).toEqual({width: 800, height: 80});
    expect(uploadGridTileSize(300, 200)).toEqual({width: 300, height: 200});
    expect(() => uploadGridTileSize(0, 10)).toThrow();
});

test('grid tile is a WebP at the tile size, drawn through halving steps', async () => {
    encoder = () => new Blob(['webp'], {type: 'image/webp'});
    const result = await generateUploadGridTile({width: 6000, height: 4000} as OffscreenCanvas);
    expect(result).toMatchObject({width: 600, height: 400, quality: .72});
    expect(result.blob.type).toBe('image/webp');
    expect(encodes).toEqual([{width: 600, height: 400, quality: .72}]);
    expect(validUploadGridTile(result)).toBe(true);
});

test('a browser that cannot encode WebP (PNG fallback) or exceeds the cap yields no tile', async () => {
    encoder = () => new Blob(['png'], {type: 'image/png'});
    await expect(generateUploadGridTile({width: 6000, height: 4000} as OffscreenCanvas)).rejects.toThrow();
    encoder = () => new Blob([new Uint8Array(150_001)], {type: 'image/webp'});
    await expect(generateUploadGridTile({width: 6000, height: 4000} as OffscreenCanvas)).rejects.toThrow();
    expect(validUploadGridTile({blob: new Blob(['x'], {type: 'image/webp'}), width: 401, height: 500, quality: .72})).toBe(false);
});
