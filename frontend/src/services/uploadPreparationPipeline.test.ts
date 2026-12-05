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
