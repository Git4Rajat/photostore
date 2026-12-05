import {Blob as NodeBlob} from 'node:buffer';

const mocks = vi.hoisted(() => ({prepare: vi.fn(), dispose: vi.fn(), fetch: vi.fn(), exif: vi.fn(), exifWorkers: vi.fn(), preparer: vi.fn()}));
vi.mock('./uploadAssetPreparation', () => ({UploadAssetPreparer: class {
    constructor(...args: unknown[]) { mocks.preparer(...args); }
    prepare = mocks.prepare;
    dispose = mocks.dispose;
}}));
vi.mock('../utils/browserExifTool', () => ({extractBrowserExif: mocks.exif, setBrowserExifWorkers: mocks.exifWorkers}));
import {BLOB_HOST_CONNECTIONS, BLOB_PRIORITY_SMALL, blobHostGate, UploadPreparationPipeline, preparedThumbnail} from './uploadPreparationPipeline';
import {BASE_PREPARATION_LIMITS, FAST_PREPARATION_LIMITS} from './uploadPreparationLimits';

const browserVerdict = {ok: true, result: {source: 'browser_exiftool', verifiedComplete: true, exifToolJson: {'EXIF:Make': 'Canon'}}};

const source = () => new File(['source'], 'photo.cr3');
const targets = {previewBlobUrl: 'https://storage/preview', thumbnailBlobUrl: 'https://storage/thumb'};
const assets = () => ({status: 'generated', preview: {blob: new Blob(['preview'], {type: 'image/jpeg'})},
    thumbnail: {blob: new Blob(['thumb'], {type: 'image/jpeg'})}});

beforeEach(() => {
    vi.useFakeTimers(); vi.clearAllMocks();
    vi.stubGlobal('Blob', NodeBlob);
    vi.stubGlobal('fetch', mocks.fetch);
    mocks.prepare.mockResolvedValue(assets());
    mocks.fetch.mockResolvedValue({ok: true, status: 201});
    mocks.exif.mockResolvedValue(browserVerdict);
});
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

test('only successful uploads are attached to finalization', async () => {
    const pipeline = new UploadPreparationPipeline();
    mocks.fetch.mockResolvedValueOnce({ok: true, status: 201}).mockResolvedValueOnce({ok: false, status: 403});
    const result = await pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    expect(result).toMatchObject({
        clientProcessing: {preview: {alreadyUploaded: true, source: 'browser_upload'}}});
    expect(result.clientProcessing?.thumbnail).toBeUndefined();
    expect(result.preparationReport?.assets.preview).toMatchObject({generation: 'generated', upload: 'uploaded', httpStatus: 201});
    expect(result.preparationReport?.assets.thumbnail).toMatchObject({generation: 'generated', upload: 'failed', uploadReason: 'http_error', httpStatus: 403});
    expect(result.preparationReport?.assets.metadata).toMatchObject({generation: 'skipped', generationReason: 'missing_target'});
    expect(mocks.fetch.mock.calls[0][1].headers['x-ms-blob-type']).toBe('BlockBlob');
    pipeline.dispose();
});

test('final-name targets are written create-only and finalization echoes the derivative id', async () => {
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(source(), 'a'.repeat(64), {...targets, derivativeId: 'd'.repeat(32)}, new AbortController().signal);
    expect(result.clientProcessing).toMatchObject({
        preview: {alreadyUploaded: true, derivativeId: 'd'.repeat(32)}, thumbnail: {alreadyUploaded: true, derivativeId: 'd'.repeat(32)}});
    for (const call of mocks.fetch.mock.calls) expect(call[1].headers['If-None-Match']).toBe('*');
    pipeline.dispose();
});

test('a grid tile is written create-only at its own target and claimed at finalization', async () => {
    const pipeline = new UploadPreparationPipeline();
    mocks.prepare.mockResolvedValue({...assets(), gridTile: {blob: new Blob(['tile'], {type: 'image/webp'}), width: 600, height: 400}});
    const result = await pipeline.start(source(), 'a'.repeat(64), {...targets, gridBlobUrl: 'https://storage/grid'}, new AbortController().signal);
    expect(mocks.prepare.mock.calls[0][1]).toMatchObject({gridTile: true});
    expect(result.clientProcessing?.grid).toEqual({alreadyUploaded: true, source: 'browser_upload'});
    const put = mocks.fetch.mock.calls.find(call => call[0] === 'https://storage/grid')!;
    expect(put[1].headers).toMatchObject({'Content-Type': 'image/webp', 'If-None-Match': '*'});
    pipeline.dispose();
});

test('a failed grid PUT, a missing tile or no grid target leaves no claim and does not touch the other uploads', async () => {
    const pipeline = new UploadPreparationPipeline();
    const tile = {blob: new Blob(['tile'], {type: 'image/webp'}), width: 600, height: 400};
    mocks.prepare.mockResolvedValue({...assets(), gridTile: tile});
    mocks.fetch.mockImplementation(async (url: string) => url === 'https://storage/grid' ? {ok: false, status: 403} : {ok: true, status: 201});
    const failed = await pipeline.start(source(), 'a'.repeat(64), {...targets, gridBlobUrl: 'https://storage/grid'}, new AbortController().signal);
    expect(failed.clientProcessing?.grid).toBeUndefined();
    expect(failed.clientProcessing?.preview).toMatchObject({alreadyUploaded: true});
    mocks.prepare.mockResolvedValue(assets());
    const missing = await pipeline.start(source(), 'a'.repeat(64), {...targets, gridBlobUrl: 'https://storage/grid'}, new AbortController().signal);
    expect(missing.clientProcessing?.grid).toBeUndefined();
    mocks.prepare.mockResolvedValue({...assets(), gridTile: tile});
    mocks.fetch.mockClear();
    const untargeted = await pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    expect(untargeted.clientProcessing?.grid).toBeUndefined();
    expect(mocks.prepare.mock.calls.at(-1)![1]).toMatchObject({gridTile: false});
    expect(mocks.fetch.mock.calls.map(call => call[0])).not.toContain('https://storage/grid');
    pipeline.dispose();
});

test('staging targets send no create-only header and carry no derivative id', async () => {
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    expect(result.clientProcessing?.preview).toEqual({alreadyUploaded: true, source: 'browser_upload'});
    for (const call of mocks.fetch.mock.calls) expect(call[1].headers['If-None-Match']).toBeUndefined();
    pipeline.dispose();
});

test('a final-name retry that finds the blob already written counts as uploaded; a first-try conflict does not', async () => {
    const pipeline = new UploadPreparationPipeline();
    mocks.fetch.mockResolvedValueOnce({ok: false, status: 409});
    const first = await pipeline.start(source(), 'a'.repeat(64), {thumbnailBlobUrl: 'https://storage/thumb', derivativeId: 'd'.repeat(32)}, new AbortController().signal);
    expect(first.clientProcessing?.thumbnail).toBeUndefined();
    mocks.fetch.mockReset();
    mocks.fetch.mockResolvedValueOnce({ok: false, status: 503, headers: {get: () => null}}).mockResolvedValueOnce({ok: false, status: 409});
    const retry = pipeline.start(source(), 'a'.repeat(64), {thumbnailBlobUrl: 'https://storage/thumb', derivativeId: 'd'.repeat(32)}, new AbortController().signal);
    await vi.runAllTimersAsync();
    expect((await retry).clientProcessing?.thumbnail).toMatchObject({alreadyUploaded: true, derivativeId: 'd'.repeat(32)});
    pipeline.dispose();
});

test.each([
    'photo.HEIC', 'photo.heif', 'photo.HIF',
    'photo.jpg', 'photo.jpeg', 'photo.png', 'photo.webp', 'photo.tiff',
    'photo.cr3', 'photo.nef', 'photo.dng',
])('generates the offered thumbnail for %s without a preview target', async name => {
    const pipeline = new UploadPreparationPipeline();
    const file = new File(['source'], name);
    const result = await pipeline.start(file, 'a'.repeat(64), {thumbnailBlobUrl: targets.thumbnailBlobUrl}, new AbortController().signal);
    expect(mocks.prepare).toHaveBeenCalledWith(file, expect.anything());
    expect(result.clientProcessing?.thumbnail).toMatchObject({alreadyUploaded: true});
    expect(result.preparationReport?.assets.thumbnail).toMatchObject({target: true, generation: 'generated', upload: 'uploaded'});
    expect(result.preparationReport?.assets.preview).toMatchObject({target: false, generation: 'skipped', generationReason: 'missing_target'});
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
    pipeline.dispose();
});

test('asset PUTs are marked high priority so they are not stuck behind slower chunk PUTs sharing the same origin', async () => {
    const pipeline = new UploadPreparationPipeline();
    await pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    expect(mocks.fetch.mock.calls.length).toBeGreaterThan(0);
    for (const call of mocks.fetch.mock.calls) {
        expect(call[1].priority).toBe('high');
    }
    pipeline.dispose();
});

test.each(['IMG_0127.HEIC', 'photo.jpg', 'sample_001.cr3', 'sample_001.rw2', 'sample_001.3fr', 'sample_001.dng'])('browser EXIF runs for %s and attaches the verdict', async name => {
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(new File(['x'], name), 'a'.repeat(64), targets, new AbortController().signal);
    expect(mocks.exif).toHaveBeenCalledTimes(1);
    expect(result.clientProcessing?.exif).toEqual(browserVerdict.result);
    expect(result.clientProcessingReport).toEqual([expect.objectContaining({step: 'exif', status: 'done', reason: 'done', runtime: 'browser-exiftool-wasm'})]);
    pipeline.dispose();
});

test('browser EXIF runs on a file above the metadata packet size without changing its upload', async () => {
    const big = new File([new Uint8Array(300 * 1024 * 1024)], 'sample_001.raf');
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(big, 'a'.repeat(64), targets, new AbortController().signal);
    expect(mocks.exif).toHaveBeenCalledTimes(1);
    expect(result.clientProcessing?.exif).toEqual(browserVerdict.result);
    pipeline.dispose();
});

test.each([
    ['timeout', 'failed', 'unknown_error'],
    ['parse_error', 'failed', 'unknown_error'],
    ['unsupported_runtime', 'unsupported', 'unsupported_runtime'],
    ['tool_unavailable', 'unsupported', 'unsupported_runtime'],
])('browser EXIF failure %s reports %s so the server fallback runs', async (reason, status, reportReason) => {
    mocks.exif.mockResolvedValue({ok: false, reason, ms: 12});
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(new File(['x'], 'sample_001.cr3'), 'a'.repeat(64), targets, new AbortController().signal);
    expect(result.clientProcessing?.exif).toBeUndefined();
    expect(result.clientProcessingReport).toEqual([expect.objectContaining({
        step: 'exif', status, reason: reportReason, browserExifReason: reason, browserExifMs: 12,
    })]);
    pipeline.dispose();
});

test('a file read failure reports browser EXIF failed so the server fallback runs', async () => {
    const file = new File(['x'], 'sample_001.cr3');
    vi.spyOn(file, 'arrayBuffer').mockRejectedValue(new DOMException('read failed', 'NotReadableError'));
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(file, 'a'.repeat(64), targets, new AbortController().signal);
    expect(mocks.exif).not.toHaveBeenCalled();
    expect(result.clientProcessing?.exif).toBeUndefined();
    expect(result.clientProcessingReport).toEqual([expect.objectContaining({
        step: 'exif', status: 'failed', reason: 'unknown_error', browserExifReason: 'read_error',
    })]);
    pipeline.dispose();
});

test('browser EXIF is not run for videos', async () => {
    metadataWorker();
    mocks.prepare.mockResolvedValue({status: 'generated', thumbnail: assets().thumbnail, runtime: 'ffmpeg_wasm'});
    const pipeline = new UploadPreparationPipeline();
    await pipeline.start(new File(['video'], 'clip.mkv'), 'a'.repeat(64), {thumbnailBlobUrl: 'https://storage/thumb'}, new AbortController().signal);
    expect(mocks.exif).not.toHaveBeenCalled();
    pipeline.dispose();
});

test.each(['photo.HEIC', 'photo.heif', 'photo.HIF', 'photo.jpg', 'photo.png', 'photo.webp', 'photo.tiff', 'photo.cr3', 'photo.nef', 'photo.dng'])(
    'metadata-only target for %s uploads metadata and extracts EXIF without image generation', async name => {
    metadataWorker();
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(new File(['source'], name), 'a'.repeat(64), {
        metadataBlobUrl: 'https://storage/metadata', uploadPreparationEnabled: true,
    }, new AbortController().signal);
    expect(mocks.prepare).not.toHaveBeenCalled();
    expect(mocks.exif).toHaveBeenCalledTimes(1);
    expect(result.clientProcessing?.exif).toEqual(browserVerdict.result);
    expect(result.clientMetadata).toBeDefined();
    expect(result.clientProcessing?.preview).toBeUndefined();
    expect(result.clientProcessing?.thumbnail).toBeUndefined();
    expect(result.preparationReport?.assets.metadata).toMatchObject({target: true, generation: 'generated', upload: 'uploaded'});
    for (const kind of ['preview', 'thumbnail'] as const) {
        expect(result.preparationReport?.assets[kind]).toMatchObject({target: false, generation: 'skipped', generationReason: 'missing_target'});
    }
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
    expect(mocks.fetch.mock.calls[0][0]).toBe('https://storage/metadata');
    pipeline.dispose();
});

test('a small packet is sent inline with the finalize request instead of a blob PUT', async () => {
    metadataWorker();
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(new File(['source'], 'photo.jpg'), 'a'.repeat(64), {
        metadataBlobUrl: 'https://storage/metadata', metadataInlineMaxBytes: 16 * 1024, uploadPreparationEnabled: true,
    }, new AbortController().signal);
    expect(mocks.fetch).not.toHaveBeenCalled();
    expect(typeof result.clientMetadata?.inline).toBe('string');
    expect(atob(result.clientMetadata!.inline!)).toBe('packet');
    expect(result.preparationReport?.assets.metadata).toMatchObject({generation: 'generated', upload: 'uploaded'});
    pipeline.dispose();
});

test('a packet over the inline limit, or no inline offer, keeps the blob PUT', async () => {
    for (const limit of [1, undefined]) {
        mocks.fetch.mockClear();
        metadataWorker();
        const pipeline = new UploadPreparationPipeline();
        const result = await pipeline.start(new File(['source'], 'photo.jpg'), 'a'.repeat(64), {
            metadataBlobUrl: 'https://storage/metadata', metadataInlineMaxBytes: limit, uploadPreparationEnabled: true,
        }, new AbortController().signal);
        expect(mocks.fetch).toHaveBeenCalledTimes(1);
        expect(result.clientMetadata?.inline).toBeUndefined();
        pipeline.dispose();
    }
});

test('reports preview byte reuse without changing finalization trust or upload handling', async () => {
    const prepared = assets();
    mocks.prepare.mockResolvedValue({...prepared, preview: {...prepared.preview, passthrough: true}});
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    expect(result.preparationReport?.assets.preview.passthrough).toBe(true);
    expect(result.preparationReport?.assets.thumbnail.passthrough).toBeUndefined();
    expect(result.clientProcessing?.preview).toEqual({alreadyUploaded: true, source: 'browser_upload'});
    pipeline.dispose();
});

test.each(['ffmpeg_wasm', 'embedded_video_jpeg'])('video prepares %s thumbnail and metadata without uploading an image preview', async runtime => {
    metadataWorker();
    mocks.prepare.mockResolvedValue({status: 'generated', thumbnail: assets().thumbnail, runtime, readBytes: 12000, readCalls: 14});
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(new File(['video'], 'clip.mkv'), 'a'.repeat(64), {
        thumbnailBlobUrl: 'https://storage/thumb', metadataBlobUrl: 'https://storage/metadata', uploadPreparationEnabled: true,
    }, new AbortController().signal);
    expect(result.clientProcessing?.thumbnail.alreadyUploaded).toBe(true);
    expect(result.clientProcessing?.preview).toBeUndefined();
    expect(result.clientMetadata).toBeDefined();
    expect(result.preparationReport?.assets.thumbnail.runtime).toBe(runtime);
    expect(result.preparationReport?.assets.thumbnail).toMatchObject({readBytes: 12000, readCalls: 14});
    expect(result.preparationReport?.assets.preview.generation).toBe('skipped');
    expect(mocks.fetch).toHaveBeenCalledTimes(2);
    pipeline.dispose();
});

test('bounded admission queues excess files until uploads release a job slot', async () => {
    mocks.fetch.mockImplementation(() => new Promise(resolve => setTimeout(() => resolve({ok: true, status: 201}), 1000)));
    const pipeline = new UploadPreparationPipeline();
    const jobs = Array.from({length: 5}, () => pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal));
    const sixth = pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(0);
    expect(mocks.prepare).toHaveBeenCalledTimes(5);
    await vi.advanceTimersByTimeAsync(10_000);
    const results = await Promise.all([...jobs, sixth]);
    expect(mocks.prepare).toHaveBeenCalledTimes(6);
    expect(results.every(result => result.clientProcessing?.preview && result.clientProcessing?.thumbnail)).toBe(true);
    expect(results[5].preparationReport?.admissionMs).toBeGreaterThanOrEqual(1000);
    expect(results.every(result => result.preparationReport?.reason !== 'busy')).toBe(true);
    pipeline.dispose();
});

test('the fast limits size the decoder, admission and PUT gates together', async () => {
    metadataWorker();
    let active = 0, maximum = 0;
    mocks.fetch.mockImplementation(() => new Promise(resolve => {
        active++; maximum = Math.max(maximum, active);
        setTimeout(() => { active--; resolve({ok: true, status: 201}); }, 50);
    }));
    mocks.prepare.mockImplementation(() => new Promise(resolve => setTimeout(() => resolve(assets()), 500)));
    const pipeline = new UploadPreparationPipeline(FAST_PREPARATION_LIMITS);
    expect(mocks.preparer).toHaveBeenLastCalledWith(undefined, 4, undefined, 4);
    const jobs = Array.from({length: 40}, () => pipeline.start(source(), 'a'.repeat(64),
        {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal));
    await vi.advanceTimersByTimeAsync(0);
    expect(mocks.prepare).toHaveBeenCalledTimes(FAST_PREPARATION_LIMITS.admission);
    await vi.advanceTimersByTimeAsync(60_000);
    const results = await Promise.all(jobs);
    expect(maximum).toBeLessThanOrEqual(FAST_PREPARATION_LIMITS.puts);
    expect(maximum).toBeGreaterThan(BASE_PREPARATION_LIMITS.puts);
    expect(results.every(result => result.clientProcessing?.preview && result.clientProcessing?.thumbnail && result.clientMetadata)).toBe(true);
    expect(results.every(result => result.preparationReport?.reason !== 'busy')).toBe(true);
    pipeline.dispose();
});

test('the default limits keep today\'s two decoders and five admitted files', () => {
    const pipeline = new UploadPreparationPipeline();
    expect(mocks.preparer).toHaveBeenLastCalledWith(undefined, 4, undefined, 2);
    pipeline.dispose();
});

test('all 104 queued files deliver three assets while keeping the PUT cap at two', async () => {
    metadataWorker();
    let active = 0, maximum = 0;
    mocks.fetch.mockImplementation(() => new Promise(resolve => {
        active++; maximum = Math.max(maximum, active);
        setTimeout(() => { active--; resolve({ok: true, status: 201}); }, 20);
    }));
    const pipeline = new UploadPreparationPipeline();
    const jobs = Array.from({length: 104}, () => pipeline.start(source(), 'a'.repeat(64),
        {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal));
    await vi.advanceTimersByTimeAsync(10_000);
    const results = await Promise.all(jobs);
    expect(maximum).toBe(2);
    expect(mocks.prepare).toHaveBeenCalledTimes(104);
    expect(mocks.fetch).toHaveBeenCalledTimes(312);
    expect(results.every(result => result.clientProcessing?.preview && result.clientProcessing?.thumbnail && result.clientMetadata)).toBe(true);
    expect(results.every(result => result.preparationReport?.reason !== 'busy')).toBe(true);
    pipeline.dispose();
});

test('bounds PUT concurrency and abort drains waiting jobs', async () => {
    let active = 0, maximum = 0;
    mocks.fetch.mockImplementation((_url, {signal}) => new Promise((_resolve, reject) => {
        active++; maximum = Math.max(maximum, active);
        signal.addEventListener('abort', () => { active--; reject(new Error('aborted')); }, {once: true});
    }));
    const pipeline = new UploadPreparationPipeline();
    const jobs = Array.from({length: 5}, () => pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal));
    await vi.advanceTimersByTimeAsync(240_000);
    expect(maximum).toBe(2);
    const results = await Promise.all(jobs);
    expect(results.every(result => !result.clientProcessing?.preview && !result.clientProcessing?.thumbnail)).toBe(true);
    expect(results.every(result => result.preparationReport?.assets.preview.upload === 'failed')).toBe(true);
    expect(results.every(result => result.preparationReport?.assets.preview.uploadReason === 'upload_timeout')).toBe(true);
    expect(results.every(result => result.preparationReport?.assets.thumbnail.uploadReason === 'upload_timeout')).toBe(true);
    pipeline.dispose();
});

test('unsupported decoding and pre-aborted files keep original-only finalization', async () => {
    mocks.prepare.mockResolvedValue({status: 'fallback'});
    const pipeline = new UploadPreparationPipeline();
    const controller = new AbortController();
    const failed = await pipeline.start(source(), 'a'.repeat(64), targets, controller.signal);
    expect(failed.clientProcessing?.preview).toBeUndefined();
    expect(failed.clientProcessing?.thumbnail).toBeUndefined();
    expect(failed.preparationReport?.assets.preview.generation).toBe('failed');
    controller.abort();
    expect(await pipeline.start(source(), 'a'.repeat(64), targets, controller.signal)).toMatchObject({preparationReport: {reason: 'caller_aborted'}});
    expect(mocks.prepare).toHaveBeenCalledTimes(1);
    pipeline.dispose();
});

test('backend capability and format gates are recorded without starting workers', async () => {
    const pipeline = new UploadPreparationPipeline();
    const disabled = await pipeline.start(source(), 'a'.repeat(64), {...targets, uploadPreparationEnabled: false}, new AbortController().signal);
    expect(disabled.preparationReport?.reason).toBe('backend_disabled');
    expect(mocks.prepare).not.toHaveBeenCalled();
    const result = await pipeline.start(source(), 'a'.repeat(64), {...targets, metadataPreparationReason: 'unqualified_family'}, new AbortController().signal);
    expect(result.preparationReport?.assets.metadata).toMatchObject({target: false, generation: 'skipped', generationReason: 'unqualified_family'});
    pipeline.dispose();
});

test.each([
    [{status: 'generated', packet: {}}, 'packet_invalid'],
    [{status: 'fallback', reason: 'metadata_budget'}, 'metadata_budget'],
])('metadata failures remain distinguishable from successful derivatives', async (data, reason) => {
    const terminate = vi.fn();
    vi.stubGlobal('Worker', class {
        onmessage?: (event: {data: unknown}) => void;
        terminate = terminate;
        postMessage() { queueMicrotask(() => this.onmessage?.({data})); }
    });
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(source(), 'a'.repeat(64), {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal);
    expect(result.clientProcessing?.preview.alreadyUploaded).toBe(true);
    expect(result.clientMetadata).toBeUndefined();
    expect(result.preparationReport?.assets.metadata).toMatchObject({generation: 'failed', generationReason: reason, upload: 'not_attempted'});
    expect(terminate).toHaveBeenCalledOnce();
    pipeline.dispose();
});

test('network retries preserve successful metadata and derivatives', async () => {
    const descriptor = {version: 1, bytes: 6, sha256: 'b'.repeat(64), sourceSha256: 'a'.repeat(64)};
    vi.stubGlobal('Worker', class {
        onmessage?: (event: {data: unknown}) => void;
        terminate() {}
        postMessage() { queueMicrotask(() => this.onmessage?.({data: {status: 'generated', packet: {
            blob: new Blob(['packet'], {type: 'application/octet-stream'}), descriptor}}})); }
    });
    let previewAttempts = 0;
    mocks.fetch.mockImplementation(async url => {
        if (url === targets.previewBlobUrl && ++previewAttempts === 1) throw new Error('https://storage/?secret');
        return {ok: true, status: 201};
    });
    const pipeline = new UploadPreparationPipeline();
    const pending = pipeline.start(source(), 'a'.repeat(64), {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(1000);
    const result = await pending;
    expect(result.clientMetadata).toEqual(descriptor);
    expect(result.clientProcessing?.preview.alreadyUploaded).toBe(true);
    expect(result.preparationReport?.assets.preview).toMatchObject({generation: 'generated', upload: 'uploaded', attempts: 2});
    expect(result.preparationReport?.assets.preview.uploadReason).toBeUndefined();
    expect(result.preparationReport?.assets.metadata).toMatchObject({generation: 'generated', upload: 'uploaded', bytes: 6});
    expect(JSON.stringify(result.preparationReport)).not.toContain('secret');
    pipeline.dispose();
});

function metadataWorker(respond = true) {
    vi.stubGlobal('Worker', class {
        onmessage?: (event: {data: unknown}) => void;
        terminate() {}
        postMessage() {
            if (respond) queueMicrotask(() => this.onmessage?.({data: {status: 'generated', packet: {
                blob: new Blob(['packet'], {type: 'application/octet-stream'}), descriptor: {version: 1}}}}));
        }
    });
}

test('uploads ready metadata during decoding and gives derivatives independent upload deadlines', async () => {
    metadataWorker();
    mocks.prepare.mockImplementation(() => new Promise(resolve => setTimeout(() => resolve(assets()), 30_000)));
    mocks.fetch.mockImplementation(url => url.endsWith('/metadata') ? Promise.resolve({ok: true, status: 201})
        : new Promise(resolve => setTimeout(() => resolve({ok: true, status: 201}), 25_000)));
    const pipeline = new UploadPreparationPipeline();
    const pending = pipeline.start(source(), 'a'.repeat(64), {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(1000);
    expect(mocks.fetch.mock.calls.map(([url]) => url)).toEqual(['https://storage/metadata']);
    await vi.advanceTimersByTimeAsync(54_000);
    const result = await pending;
    expect(result.clientMetadata).toBeDefined();
    expect(result.clientProcessing?.preview.alreadyUploaded).toBe(true);
    expect(result.clientProcessing?.thumbnail.alreadyUploaded).toBe(true);
    pipeline.dispose();
});

test('metadata generation timeout does not cancel successful derivatives', async () => {
    metadataWorker(false);
    const pipeline = new UploadPreparationPipeline();
    const pending = pipeline.start(source(), 'a'.repeat(64), {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(30_000);
    const result = await pending;
    expect(result.clientProcessing?.preview).toBeDefined();
    expect(result.clientProcessing?.thumbnail).toBeDefined();
    expect(result.preparationReport?.assets.metadata.generationReason).toBe('generation_timeout');
    pipeline.dispose();
});

test('an unexpected decoder error does not discard uploaded metadata', async () => {
    metadataWorker();
    mocks.prepare.mockRejectedValue(new Error('unexpected decoder failure'));
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(source(), 'a'.repeat(64), {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal);
    expect(result.clientMetadata).toBeDefined();
    expect(result.preparationReport?.reason).toBe('internal_error');
    pipeline.dispose();
});

test.each([408, 429, 500, 502, 503, 504])('retries transient HTTP %i failures within the asset budget', async status => {
    let attempts = 0;
    mocks.fetch.mockImplementation(async url => url === targets.previewBlobUrl && ++attempts < 3
        ? {ok: false, status} : {ok: true, status: 201});
    const pipeline = new UploadPreparationPipeline();
    const pending = pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(2000);
    const result = await pending;
    expect(result.preparationReport?.assets.preview).toMatchObject({upload: 'uploaded', attempts: 3, httpStatus: 201});
    expect(result.clientProcessing?.preview).toBeDefined();
    pipeline.dispose();
});

test('exhausted transient retries affect only the failing asset', async () => {
    mocks.fetch.mockImplementation(async url => url === targets.previewBlobUrl ? {ok: false, status: 503} : {ok: true, status: 201});
    const pipeline = new UploadPreparationPipeline();
    const pending = pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(2000);
    const result = await pending;
    expect(result.clientProcessing?.preview).toBeUndefined();
    expect(result.clientProcessing?.thumbnail).toBeDefined();
    expect(result.preparationReport?.assets.preview).toMatchObject({upload: 'failed', attempts: 3, httpStatus: 503});
    pipeline.dispose();
});

test('honors Retry-After without waiting past the asset upload budget', async () => {
    mocks.fetch.mockImplementation(async url => url === targets.previewBlobUrl
        ? {ok: false, status: 429, headers: new Headers({'Retry-After': '120'})} : {ok: true, status: 201});
    const pipeline = new UploadPreparationPipeline();
    const pending = pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(45_000);
    const result = await pending;
    expect(result.preparationReport?.assets.preview).toMatchObject({upload: 'failed', uploadReason: 'upload_timeout', attempts: 1});
    expect(result.clientProcessing?.thumbnail).toBeDefined();
    pipeline.dispose();
});

test('cancellation removes queued PUTs immediately without canceling other files', async () => {
    mocks.fetch.mockImplementation((_url, {signal}) => new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => reject(new Error('aborted')), {once: true});
    }));
    const pipeline = new UploadPreparationPipeline();
    const active = pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    const controller = new AbortController();
    const queued = pipeline.start(source(), 'a'.repeat(64), targets, controller.signal);
    await vi.advanceTimersByTimeAsync(0);
    expect(mocks.fetch).toHaveBeenCalledTimes(2);
    controller.abort();
    expect((await queued).preparationReport?.reason).toBe('caller_aborted');
    expect(mocks.fetch).toHaveBeenCalledTimes(2);
    pipeline.dispose(); await active;
});

test('cancellation during retry backoff prevents further attempts', async () => {
    mocks.fetch.mockResolvedValue({ok: false, status: 503});
    const pipeline = new UploadPreparationPipeline();
    const controller = new AbortController();
    const pending = pipeline.start(source(), 'a'.repeat(64), targets, controller.signal);
    await vi.advanceTimersByTimeAsync(0);
    controller.abort();
    const result = await pending;
    await vi.advanceTimersByTimeAsync(2000);
    expect(mocks.fetch).toHaveBeenCalledTimes(2);
    expect(result.preparationReport?.assets.preview).toMatchObject({upload: 'aborted', attempts: 1, uploadReason: 'caller_aborted'});
    pipeline.dispose();
});

test('dispose drains active and admission-queued files without starting queued decoders', async () => {
    mocks.prepare.mockImplementation((_file, {signal}) => new Promise(resolve => signal.addEventListener('abort',
        () => resolve({status: 'fallback', reason: 'aborted'}), {once: true})));
    const pipeline = new UploadPreparationPipeline();
    const jobs = Array.from({length: 100}, () => pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal));
    await vi.advanceTimersByTimeAsync(0);
    expect(mocks.prepare).toHaveBeenCalledTimes(5);
    pipeline.dispose();
    const results = await Promise.all(jobs);
    expect(results.every(result => result.preparationReport?.reason === 'disposed')).toBe(true);
    expect(mocks.prepare).toHaveBeenCalledTimes(5);
    expect(mocks.fetch).not.toHaveBeenCalled();
});

test('metadata takes the next PUT slot ahead of queued derivatives', async () => {
    metadataWorker();
    const resolveFetch: Array<() => void> = [];
    mocks.fetch.mockImplementation((_url, {signal}) => new Promise((resolve, reject) => {
        resolveFetch.push(() => resolve({ok: true, status: 201}));
        signal.addEventListener('abort', () => reject(new Error('aborted')), {once: true});
    }));
    const pipeline = new UploadPreparationPipeline();
    const first = pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(0);
    const second = pipeline.start(source(), 'a'.repeat(64), {...targets, metadataBlobUrl: 'https://storage/metadata'}, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(0);
    resolveFetch[0]();
    await vi.advanceTimersByTimeAsync(0);
    expect(mocks.fetch.mock.calls[2][0]).toBe('https://storage/metadata');
    pipeline.dispose(); await Promise.all([first, second]);
});

test('reuses photo metadata workers with independent packets and releases them on dispose', async () => {
    const instances: Array<{terminate: ReturnType<typeof vi.fn>; postMessage: ReturnType<typeof vi.fn>}> = [];
    vi.stubGlobal('Worker', class {
        onmessage?: (event: {data: unknown}) => void;
        onerror?: () => void;
        terminate = vi.fn();
        constructor() { instances.push(this); }
        postMessage = vi.fn(({sha256}) => queueMicrotask(() => this.onmessage?.({data: {
            status: 'generated', packet: {blob: new Blob(['packet']), descriptor: {
                version: 1, bytes: 6, sha256: 'c'.repeat(64), sourceSha256: sha256}},
        }})));
    });
    const pipeline = new UploadPreparationPipeline();
    for (const hash of ['a'.repeat(64), 'b'.repeat(64)]) {
        const result = await pipeline.start(source(), hash, {metadataBlobUrl: 'https://storage/metadata', uploadPreparationEnabled: true}, new AbortController().signal);
        expect(result.clientMetadata?.sourceSha256).toBe(hash);
    }
    expect(instances).toHaveLength(1);
    expect(instances[0].postMessage).toHaveBeenCalledTimes(2);
    expect(instances[0].terminate).not.toHaveBeenCalled();
    pipeline.dispose();
    expect(instances[0].terminate).toHaveBeenCalledOnce();
});

test.each(['abort', 'timeout', 'error'])('discards metadata workers after %s before processing another photo', async (failure) => {
    const instances: Array<{onmessage?: (event: {data: unknown}) => void; onerror?: () => void; terminate: ReturnType<typeof vi.fn>}> = [];
    vi.stubGlobal('Worker', class {
        onmessage?: (event: {data: unknown}) => void;
        onerror?: () => void;
        terminate = vi.fn();
        constructor() { instances.push(this); }
        postMessage() {
            if (instances.length > 1) queueMicrotask(() => this.onmessage?.({data: {
                status: 'generated', packet: {blob: new Blob(['packet']), descriptor: {version: 1}},
            }}));
        }
    });
    const pipeline = new UploadPreparationPipeline();
    const target = {metadataBlobUrl: 'https://storage/metadata', uploadPreparationEnabled: true};
    const controller = new AbortController();
    const first = pipeline.start(source(), 'a'.repeat(64), target, controller.signal);
    await vi.advanceTimersByTimeAsync(0);
    const stale = instances[0].onmessage!;
    if (failure === 'abort') controller.abort();
    if (failure === 'timeout') await vi.advanceTimersByTimeAsync(30_000);
    if (failure === 'error') instances[0].onerror?.();
    await first;
    expect(instances[0].terminate).toHaveBeenCalledOnce();
    const next = pipeline.start(source(), 'b'.repeat(64), target, new AbortController().signal);
    stale({data: {status: 'generated', packet: {blob: new Blob(['stale']), descriptor: {version: 1}}}});
    const result = await next;
    expect(instances).toHaveLength(2);
    expect(result.preparationReport?.assets.metadata.generation).toBe('generated');
    pipeline.dispose();
});

test('exposes the drawn thumbnail for the gallery without adding it to the finalize payload', async () => {
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    expect(preparedThumbnail(result)).toBeInstanceOf(NodeBlob);
    expect(Object.keys(result)).not.toContain('thumbnail');
    expect(Object.keys(result).sort()).toEqual(['clientProcessing', 'clientProcessingReport', 'preparationReport']);   // all that `...prepared` sends
    expect(preparedThumbnail(undefined)).toBeUndefined();
    pipeline.dispose();
});

test('no thumbnail is exposed when preparation fell back', async () => {
    mocks.prepare.mockResolvedValue({status: 'fallback', reason: 'busy'});
    const pipeline = new UploadPreparationPipeline();
    const result = await pipeline.start(source(), 'a'.repeat(64), targets, new AbortController().signal);
    expect(preparedThumbnail(result)).toBeUndefined();
    pipeline.dispose();
});

test('the pipeline asks for the ExifTool worker count in its limits', () => {
    mocks.exifWorkers.mockClear();
    new UploadPreparationPipeline(FAST_PREPARATION_LIMITS).dispose();
    expect(mocks.exifWorkers).toHaveBeenLastCalledWith(FAST_PREPARATION_LIMITS.exifWorkers);
    new UploadPreparationPipeline(BASE_PREPARATION_LIMITS).dispose();
    expect(mocks.exifWorkers).toHaveBeenLastCalledWith(1);
    expect(FAST_PREPARATION_LIMITS.exifWorkers).toBeGreaterThan(1);
});

test('a small PUT takes the next free blob connection ahead of queued block PUTs, and its budget starts then', async () => {
    const signal = new AbortController().signal;
    const held = await Promise.all(Array.from({length: BLOB_HOST_CONNECTIONS}, () => blobHostGate.acquire(signal)));
    const order: string[] = [];
    const block = blobHostGate.acquire(signal).then(r => { order.push('block'); return r; });
    const small = blobHostGate.acquire(signal, BLOB_PRIORITY_SMALL).then(r => { order.push('small'); return r; });
    held[0]!();
    await vi.advanceTimersByTimeAsync(0);
    expect(order).toEqual(['small']);
    held.slice(1).forEach(release => release!());
    (await small)!(); (await block)!();
});
