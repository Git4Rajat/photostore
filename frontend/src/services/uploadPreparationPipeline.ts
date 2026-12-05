import {UploadAssetPreparer} from './uploadAssetPreparation';
import {BASE_PREPARATION_LIMITS, type PreparationLimits} from './uploadPreparationLimits';
import {packetToBase64, type UploadMetadataDescriptor, type UploadMetadataPacket} from '../utils/uploadMetadata';
import {isVideoFilename} from '../utils/photoDisplay';
import {extractBrowserExif, setBrowserExifWorkers} from '../utils/browserExifTool';
import {UploadWorkerReuse, discardUploadWorker, type UploadWorker} from './uploadWorkerReuse';
import {PREPARATION_ASSETS, preparationDevice, type AssetPreparationDiagnostic, type PreparationAsset, type UploadPreparationReport} from '../utils/uploadPreparationDiagnostics';

export interface PreparedUpload {
    clientProcessing?: Record<string, any>;
    clientProcessingReport?: Array<Record<string, unknown>>;
    clientMetadata?: UploadMetadataDescriptor;
    preparationReport?: UploadPreparationReport;
}
// The small thumbnail the preparation already drew, kept out of PreparedUpload itself because
// that object is spread into the finalize request. The gallery shows it for a photo that no
// index covers yet (services/justUploaded) instead of decoding the file a second time.
const preparedThumbnails = new WeakMap<object, Blob>();
export const preparedThumbnail = (prepared: object | undefined | null): Blob | undefined => (prepared ? preparedThumbnails.get(prepared) : undefined);
export interface UploadAssetTargets {derivativeId?: string; gridBlobUrl?: string; previewBlobUrl?: string; thumbnailBlobUrl?: string; metadataBlobUrl?: string; metadataInlineMaxBytes?: number; uploadPreparationEnabled?: boolean; metadataPreparationReason?: string;}

// Queued entries retain only File references; decoding and PUTs remain bounded.
export class PreparationGate {
    private active = 0;
    private waiting: Array<{priority: number; grant: () => void}> = [];
    constructor(private limit: number) {}

    acquire(signal: AbortSignal, priority = 0): Promise<(() => void) | null> {
        if (signal.aborted) return Promise.resolve(null);
        return new Promise(resolve => {
            const entry = {priority, grant: () => {
                signal.removeEventListener('abort', abort);
                this.active++;
                let released = false;
                resolve(() => {
                    if (released) return;
                    released = true;
                    this.active--;
                    this.waiting.shift()?.grant();
                });
            }};
            const abort = () => {
                this.waiting = this.waiting.filter(item => item !== entry);
                resolve(null);
            };
            if (this.active < this.limit) entry.grant();
            else {
                signal.addEventListener('abort', abort, {once: true});
                const index = this.waiting.findIndex(item => item.priority < priority);
                this.waiting.splice(index < 0 ? this.waiting.length : index, 0, entry);
            }
        });
    }
}

// Every request to the blob host shares the browser's ~6-connection HTTP/1.1 ceiling. Gating them
// here, with the tiny preview/thumbnail/metadata PUTs and block-list commits ahead of the big block
// PUTs, keeps the browser's own queue empty: a small PUT waits for the next block to finish (a few
// seconds) instead of sitting behind every queued block, and its timeout only runs while it holds a
// connection. Total in flight stays at 6, so large-file throughput is unchanged.
export const BLOB_HOST_CONNECTIONS = 6;
export const BLOB_PRIORITY_SMALL = 1;
export const blobHostGate = new PreparationGate(BLOB_HOST_CONNECTIONS);

const delay = (ms: number, signal: AbortSignal): Promise<void> => new Promise(resolve => {
    const done = () => { clearTimeout(timer); signal.removeEventListener('abort', done); resolve(); };
    const timer = setTimeout(done, ms);
    signal.addEventListener('abort', done, {once: true});
    if (signal.aborted) done();
});

export class UploadPreparationPipeline {
    private preparer: UploadAssetPreparer;
    private jobs = new Set<AbortController>();
    private admission: PreparationGate;
    private puts: PreparationGate;
    private disposed = false;
    private metadataWorkers = new UploadWorkerReuse();

    private limits: PreparationLimits;
    private constrained: boolean;

    constructor(limits: PreparationLimits = BASE_PREPARATION_LIMITS, constrained = false) {
        this.limits = limits;
        this.constrained = constrained;
        this.preparer = new UploadAssetPreparer(undefined, limits.queuedDecodes, undefined, limits.decoders);
        this.admission = new PreparationGate(limits.admission);
        this.puts = new PreparationGate(limits.puts);
        setBrowserExifWorkers(limits.exifWorkers);
    }

    start(file: File, sha256: string, targets: UploadAssetTargets, signal: AbortSignal): Promise<PreparedUpload> {
        const started = performance.now();
        const report: UploadPreparationReport = {version: 1, elapsedMs: 0, device: preparationDevice(this.constrained, this.limits), assets: {
            preview: {target: !!targets.previewBlobUrl, generation: 'not_attempted', upload: 'not_attempted'},
            thumbnail: {target: !!targets.thumbnailBlobUrl, generation: 'not_attempted', upload: 'not_attempted'},
            metadata: {target: !!targets.metadataBlobUrl, generation: 'not_attempted', upload: 'not_attempted'},
        }};
        if (this.disposed || signal.aborted || targets.uploadPreparationEnabled === false
            || (!targets.previewBlobUrl && !targets.metadataBlobUrl && !targets.thumbnailBlobUrl)) {
            const reason = this.disposed ? 'disposed' : signal.aborted ? 'caller_aborted' : targets.uploadPreparationEnabled === false
                ? 'backend_disabled' : 'missing_target';
            report.reason = reason;
            for (const asset of PREPARATION_ASSETS) Object.assign(report.assets[asset], {generation: 'skipped', generationReason: reason});
            return Promise.resolve({preparationReport: report});
        }
        const controller = new AbortController();
        this.jobs.add(controller);
        const abort = () => { report.reason = 'caller_aborted'; controller.abort(); };
        signal.addEventListener('abort', abort, {once: true});
        let release: (() => void) | null = null;
        return this.admission.acquire(controller.signal).then(async slot => {
            release = slot;
            report.admissionMs = Math.round(performance.now() - started);
            if (!slot) return {preparationReport: report};
            return this.run(file, sha256, targets, controller.signal, report);
        }).catch(() => {
            report.reason ??= 'internal_error';
            return {preparationReport: report};
        }).finally(() => {
            if (controller.signal.aborted) report.reason ??= 'disposed';
            report.elapsedMs = Math.round(performance.now() - started);
            for (const asset of PREPARATION_ASSETS) {
                const diagnostic = report.assets[asset];
                if (diagnostic.generation === 'not_attempted') Object.assign(diagnostic, {
                    generation: diagnostic.target ? 'failed' : 'skipped',
                    generationReason: diagnostic.target ? report.reason || 'generation_failed'
                        : asset === 'metadata' ? targets.metadataPreparationReason || 'missing_target' : 'missing_target',
                });
                if (diagnostic.upload === 'aborted') diagnostic.uploadReason = report.reason || 'disposed';
            }
            release?.();
            signal.removeEventListener('abort', abort);
            this.jobs.delete(controller);
        });
    }

    dispose(): void {
        this.disposed = true;
        for (const controller of Array.from(this.jobs)) controller.abort();
        this.preparer.dispose();
        this.metadataWorkers.dispose();
    }

    private metadata(file: File, sha256: string, signal: AbortSignal, diagnostic: AssetPreparationDiagnostic): Promise<UploadMetadataPacket | null> {
        const started = performance.now();
        return new Promise(resolve => {
            let worker: UploadWorker | undefined;
            let settled = false;
            const timer = setTimeout(() => { diagnostic.generationReason = 'generation_timeout'; finish(null); }, 30_000);
            const finish = (packet: UploadMetadataPacket | null) => {
                if (settled) return;
                settled = true;
                clearTimeout(timer);
                diagnostic.generationMs = Math.round(performance.now() - started);
                diagnostic.generation = packet ? 'generated' : 'failed';
                if (!packet) diagnostic.generationReason ??= 'generation_failed';
                if (packet) diagnostic.bytes = packet.blob.size;
                if (worker) {
                    if (packet && !this.disposed && !isVideoFilename(file.name)) this.metadataWorkers.release(worker);
                    else discardUploadWorker(worker);
                }
                signal.removeEventListener('abort', abort);
                resolve(packet);
            };
            const abort = () => { diagnostic.generationReason = 'aborted'; finish(null); };
            if (signal.aborted) { abort(); return; }
            try {
                worker = isVideoFilename(file.name)
                    ? new Worker(new URL('../workers/videoMetadata.worker.ts', import.meta.url), {type: 'module'})
                    : this.metadataWorkers.take(() => new Worker(new URL('../workers/uploadMetadata.worker.ts', import.meta.url), {type: 'module'}));
                signal.addEventListener('abort', abort, {once: true});
                worker.onmessage = ({data}) => {
                    if (settled) return;
                    const packet = data?.packet;
                    if (data?.status === 'generated' && packet?.blob instanceof Blob && packet?.descriptor?.version === 1) {
                        if (isVideoFilename(file.name)) Object.assign(diagnostic, {
                            runtime: 'mediainfo_wasm', readBytes: packet.readBytes, readCalls: packet.readCalls,
                        });
                        if (packet.readBudgetReached) diagnostic.generationReason = 'metadata_read_budget';
                        finish(packet);
                    } else {
                        diagnostic.generationReason = data?.status === 'generated' ? 'packet_invalid' : data?.reason || 'generation_failed';
                        finish(null);
                    }
                };
                worker.onerror = () => { if (settled) return; diagnostic.generationReason = 'worker_error'; finish(null); };
                worker.postMessage({file, sha256});
            } catch { diagnostic.generationReason = 'worker_start_failed'; finish(null); }
        });
    }

    // `createOnly`: the URL is a create-only SAS at the derivative's final, immutable name. A retry after a lost
    // response finds the blob already there (409/412), which means the first attempt landed.
    private async put(url: string, blob: Blob, signal: AbortSignal, diagnostic: AssetPreparationDiagnostic, kind: PreparationAsset, createOnly = false): Promise<boolean> {
        const queuedAt = performance.now();
        const release = await this.puts.acquire(signal, kind === 'metadata' ? 1 : 0);
        diagnostic.queueMs = Math.round(performance.now() - queuedAt);
        if (!release) { diagnostic.upload = 'aborted'; return false; }
        const started = performance.now();
        const controller = new AbortController();
        let timedOut = false;
        let timer: ReturnType<typeof setTimeout> | undefined;
        const abort = () => controller.abort();
        signal.addEventListener('abort', abort, {once: true});
        if (signal.aborted) abort();
        try {
            for (let attempt = 1; attempt <= 3 && !controller.signal.aborted; attempt++) {
                diagnostic.attempts = attempt;
                let retryMs = 500 * 2 ** (attempt - 1);
                const connection = await blobHostGate.acquire(controller.signal, BLOB_PRIORITY_SMALL);
                if (!connection) break;
                // The 45 s budget (all attempts and Retry-After waits) starts once this PUT first holds
                // one of the blob host's connections, so waiting behind big block PUTs cannot spend it.
                timer ??= setTimeout(() => { timedOut = true; controller.abort(); }, 45_000);
                try {
                    const response = await fetch(url, {method: 'PUT', body: blob, signal: controller.signal,
                        priority: 'high',
                        headers: {'x-ms-blob-type': 'BlockBlob', 'Content-Type': blob.type, ...(createOnly ? {'If-None-Match': '*'} : {})}} as RequestInit);
                    diagnostic.httpStatus = response.status;
                    if (response.ok || (createOnly && attempt > 1 && (response.status === 409 || response.status === 412))) { diagnostic.upload = 'uploaded'; delete diagnostic.uploadReason; return true; }
                    diagnostic.uploadReason = 'http_error';
                    if (![408, 429, 500, 502, 503, 504].includes(response.status)) break;
                    const retryAfter = response.headers?.get('Retry-After');
                    if (retryAfter) {
                        const seconds = Number(retryAfter);
                        const wait = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(retryAfter) - Date.now();
                        if (Number.isFinite(wait)) retryMs = Math.max(retryMs, wait);
                    }
                } catch {
                    delete diagnostic.httpStatus;
                    diagnostic.uploadReason = 'network_error';
                } finally {
                    connection();
                }
                if (attempt < 3 && !controller.signal.aborted) await delay(Math.min(45_000, retryMs), controller.signal);
            }
            diagnostic.upload = signal.aborted ? 'aborted' : 'failed';
            if (controller.signal.aborted) diagnostic.uploadReason = timedOut ? 'upload_timeout' : 'aborted';
            return false;
        } finally {
            clearTimeout(timer);
            signal.removeEventListener('abort', abort);
            diagnostic.uploadMs = Math.round(performance.now() - started);
            release();
        }
    }

    private async run(file: File, sha256: string, targets: UploadAssetTargets, signal: AbortSignal, report: UploadPreparationReport): Promise<PreparedUpload> {
        const assetsStarted = performance.now();
        const result: PreparedUpload = {preparationReport: report};
        const assetsPromise = targets.previewBlobUrl || targets.thumbnailBlobUrl
            ? this.preparer.prepare(file, {signal, gridTile: !!targets.gridBlobUrl}).then(async assets => {
                for (const kind of ['preview', 'thumbnail'] as const) {
                    const diagnostic = report.assets[kind];
                    if (isVideoFilename(file.name) && kind === 'preview') {
                        Object.assign(diagnostic, {generation: 'skipped', generationReason: 'not_requested'});
                        continue;
                    }
                    if (!diagnostic.target) {
                        Object.assign(diagnostic, {generation: 'skipped', generationReason: 'missing_target'});
                        continue;
                    }
                    diagnostic.generationMs = Math.round(performance.now() - assetsStarted);
                    diagnostic.generation = assets.status === 'generated' ? 'generated' : assets.reason === 'busy' ? 'skipped' : 'failed';
                    if (assets.status === 'generated') {
                        diagnostic.bytes = assets[kind]?.blob.size; diagnostic.runtime = assets.runtime;
                        if (kind === 'preview') diagnostic.passthrough = assets.preview?.passthrough === true;
                        if (kind === 'thumbnail' && assets.readBytes !== undefined) {
                            diagnostic.readBytes = assets.readBytes; diagnostic.readCalls = assets.readCalls;
                        }
                    }
                    else diagnostic.generationReason = assets.failureReason || assets.reason || 'generation_failed';
                }
                if (assets.status === 'generated') {
                    if (assets.thumbnail?.blob) preparedThumbnails.set(result, assets.thumbnail.blob);
                    await Promise.all((['preview', 'thumbnail'] as const).map(async kind => {
                        const url = targets[kind === 'preview' ? 'previewBlobUrl' : 'thumbnailBlobUrl'];
                        const derivative = assets[kind];
                        if (url && derivative && await this.put(url, derivative.blob, signal, report.assets[kind], kind, !!targets.derivativeId)) {
                            result.clientProcessing ??= {};
                            result.clientProcessing[kind] = {alreadyUploaded: true, source: 'browser_upload',
                                ...(targets.derivativeId ? {derivativeId: targets.derivativeId} : {})};
                        }
                    }));
                    // Create-only PUT at the final grid name; the server verifies it at finalize and, without a
                    // verified tile, the clustering worker's grid job still makes one.
                    if (targets.gridBlobUrl && assets.gridTile && await this.put(targets.gridBlobUrl, assets.gridTile.blob, signal,
                        {target: true, generation: 'generated', upload: 'not_attempted'}, 'thumbnail', true)) {
                        result.clientProcessing ??= {};
                        result.clientProcessing.grid = {alreadyUploaded: true, source: 'browser_upload'};
                    }
                }
            }) : Promise.resolve(null);
        const packetPromise = targets.metadataBlobUrl ? this.metadata(file, sha256, signal, report.assets.metadata).then(async packet => {
            if (packet && targets.metadataInlineMaxBytes && packet.blob.size <= targets.metadataInlineMaxBytes && !isVideoFilename(file.name)) {
                // A small packet rides in the finalize request and the server keeps it in the photo's row: no blob write.
                result.clientMetadata = {...packet.descriptor, inline: await packetToBase64(packet.blob)};
                report.assets.metadata.upload = 'uploaded';
            } else if (packet && await this.put(targets.metadataBlobUrl!, packet.blob, signal, report.assets.metadata, 'metadata')) {
                result.clientMetadata = packet.descriptor;
            }
        }) : Promise.resolve(null);
        const exifPromise = isVideoFilename(file.name) || signal.aborted ? Promise.resolve() : (async () => {
            const started = performance.now();
            const outcome = await file.arrayBuffer()
                .then(buffer => extractBrowserExif(new Uint8Array(buffer), file.name))
                .catch(() => ({ ok: false as const, reason: 'read_error', ms: 0 }));
            const durationMs = Math.round(performance.now() - started);
            if (outcome.ok) {
                result.clientProcessing ??= {};
                result.clientProcessing.exif = outcome.result;
                result.clientProcessingReport = [...(result.clientProcessingReport ?? []), {
                    step: 'exif', status: 'done', reason: 'done', durationMs,
                    runtime: 'browser-exiftool-wasm',
                }];
            } else {
                const unsupported = outcome.reason === 'unsupported_runtime' || outcome.reason === 'tool_unavailable';
                result.clientProcessingReport = [...(result.clientProcessingReport ?? []), {
                    step: 'exif', status: unsupported ? 'unsupported' : 'failed',
                    reason: unsupported ? 'unsupported_runtime' : 'unknown_error', durationMs,
                    runtime: 'browser-exiftool-wasm', browserExifReason: outcome.reason, browserExifMs: outcome.ms,
                }];
            }
        })();
        const outcomes = await Promise.allSettled([assetsPromise, packetPromise, exifPromise]);
        if (outcomes.some(outcome => outcome.status === 'rejected')) report.reason ??= 'internal_error';
        return result;
    }
}
