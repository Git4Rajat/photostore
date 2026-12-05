import {getFileExtension} from '../utils/photoDisplay';
import {VIDEO_MAX_SOURCE_BYTES} from '../utils/videoMetadata';
import {embeddedVideoJpegs} from '../utils/videoEmbeddedThumbnail';
import {generateUploadSlotThumbnail, uploadDerivativeSize, uploadTileSize, UPLOAD_THUMBNAIL_EDGE, UPLOAD_TILE_SHORT_EDGE, type UploadDerivative} from '../utils/uploadDerivatives';

export const VIDEO_MAX_FRAME_PIXELS = 40_000_000;
const aborted = () => new DOMException('Video preparation aborted', 'AbortError');

// `tile`: the server offered the 400 px tile for the thumbnail slot, so frames are read at tile size, not 120 px.
async function nativeVideoThumbnail(file: File, signal: AbortSignal, tile = false): Promise<UploadDerivative> {
    if (signal.aborted) throw aborted();
    const video = document.createElement('video');
    const url = URL.createObjectURL(file);
    video.muted = true;
    video.playsInline = true;
    video.preload = 'metadata';
    const wait = (event: 'loadeddata' | 'seeked') => new Promise<void>((resolve, reject) => {
        const done = () => { cleanup(); resolve(); };
        const fail = () => { cleanup(); reject(new Error('Video decode unsupported')); };
        const abort = () => { cleanup(); reject(aborted()); };
        const cleanup = () => {
            clearTimeout(timer);
            video.removeEventListener(event, done);
            video.removeEventListener('error', fail);
            signal.removeEventListener('abort', abort);
        };
        const timer = setTimeout(fail, 8000);
        video.addEventListener(event, done, {once: true});
        video.addEventListener('error', fail, {once: true});
        signal.addEventListener('abort', abort, {once: true});
        if (signal.aborted) abort();
    });
    try {
        const loaded = wait('loadeddata');
        video.preload = 'auto';
        video.src = url;
        await loaded;
        if (video.videoWidth * video.videoHeight > VIDEO_MAX_FRAME_PIXELS) throw new Error('Video resource guard');
        const position = Number.isFinite(video.duration) ? Math.min(1, video.duration * .1) : 0;
        if (position > 0) { const seeking = wait('seeked'); video.currentTime = position; await seeking; }
        const {width, height} = tile ? uploadTileSize(video.videoWidth, video.videoHeight)
            : uploadDerivativeSize(video.videoWidth, video.videoHeight, UPLOAD_THUMBNAIL_EDGE);
        const canvas = new OffscreenCanvas(width, height);
        const context = canvas.getContext('2d') as OffscreenCanvasRenderingContext2D | null;
        if (!context) throw new Error('Video canvas unavailable');
        context.drawImage(video, 0, 0, width, height);
        return await generateUploadSlotThumbnail(canvas, tile);
    } finally {
        video.pause(); video.removeAttribute('src'); video.load(); URL.revokeObjectURL(url);
    }
}

export async function wasmVideoThumbnail(file: File, signal: AbortSignal, tile = false): Promise<UploadDerivative & {readBytes?: number; readCalls?: number}> {
    if (signal.aborted) throw aborted();
    const {FFmpeg} = await import('@ffmpeg/ffmpeg');
    const ffmpeg = new FFmpeg();
    const abort = () => ffmpeg.terminate();
    signal.addEventListener('abort', abort, {once: true});
    try {
        if (signal.aborted) throw aborted();
        await ffmpeg.load({classWorkerURL: new URL('/video-runtime/ffmpeg-0.12.15/worker.js', location.origin).href,
            coreURL: new URL('/video-runtime/ffmpeg-core-0.12.10.js', location.origin).href,
            wasmURL: new URL('/video-runtime/ffmpeg-core-0.12.10.wasm', location.origin).href});
        await ffmpeg.createDir('/input');
        // WORKERFS reads the File on demand; never copy a multi-GB video into MEMFS.
        const source = new File([file], 'source.' + getFileExtension(file.name), {type: file.type});
        if (!await ffmpeg.mount('WORKERFS' as import('@ffmpeg/ffmpeg').FFFSType, {files: [source]}, '/input')) throw new Error('Video mount unsupported');
        const probeCode = await ffmpeg.ffprobe(['-v', 'error', '-select_streams', 'v:0', '-show_entries',
            'stream=width,height,codec_tag_string,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation',
            '-of', 'json', '/input/' + source.name, '-o', '/dimensions.json'], 8000);
        // Pinned core 0.12.10 returns -1 for successful ffprobe (upstream #817).
        // Require fresh, valid bounded dimensions; timeout/error codes still fail.
        if (probeCode !== 0 && probeCode !== -1) throw new Error('Video decode unsupported');
        const probe = JSON.parse(String(await ffmpeg.readFile('/dimensions.json', 'utf8')));
        // The general FFmpeg 5 core recognizes these MOV sample entries but cannot decode RAW.
        if (['aprn', 'aprh'].includes(probe.streams?.[0]?.codec_tag_string)) {
            const stream = probe.streams[0];
            // Do not silently publish a stretched or incorrectly oriented RAW thumbnail.
            if ((stream.sample_aspect_ratio && !['1:1', '0:1', 'N/A'].includes(stream.sample_aspect_ratio))
                || (stream.tags?.rotate && Number(stream.tags.rotate) % 360 !== 0)
                || stream.side_data_list?.some((side: {rotation?: number}) => side.rotation !== undefined && side.rotation % 360 !== 0)) {
                throw new Error('ProRes RAW display geometry unsupported');
            }
            ffmpeg.terminate();
            const {proresRawThumbnail} = await import('./proresRawThumbnail');
            return await proresRawThumbnail(file, signal);
        }
        const {width, height} = probe.streams?.[0] || {};
        if (!Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width <= 0 || height <= 0) {
            throw new Error('Video decode unsupported');
        }
        if (width * height > VIDEO_MAX_FRAME_PIXELS) throw new Error('Video resource guard');
        for (const position of ['1', '0']) {
            const code = await ffmpeg.exec(['-v', 'error', '-threads', '1', '-ss', position, '-i', '/input/' + source.name,
                '-map', '0:v:0', '-frames:v', '1', '-an', '-sn', '-dn', '-vf',
                // Display aspect ratio includes non-square pixels and decoder autorotation.
                tile ? `scale='if(gte(dar,1),max(1,round(${UPLOAD_TILE_SHORT_EDGE}*dar)),${UPLOAD_TILE_SHORT_EDGE})':'if(gte(dar,1),${UPLOAD_TILE_SHORT_EDGE},max(1,round(${UPLOAD_TILE_SHORT_EDGE}/dar)))',setsar=1`
                    : "scale='if(gte(dar,1),120,max(1,round(120*dar)))':'if(gte(dar,1),max(1,round(120/dar)),120)',setsar=1",
                '-q:v', '4', '/thumbnail.jpg'], 10000);
            if (code !== 0) continue;
            let bytes;
            try { bytes = await ffmpeg.readFile('/thumbnail.jpg'); }
            catch { continue; } // Successful seek may reach EOF without producing a frame.
            if (!(bytes instanceof Uint8Array) || !bytes.length) continue;
            const pixels = await createImageBitmap(new Blob([bytes], {type: 'image/jpeg'}));
            try { return await generateUploadSlotThumbnail(pixels, tile); } finally { pixels.close(); }
        }
        throw new Error('Video decode unsupported');
    } finally { signal.removeEventListener('abort', abort); ffmpeg.terminate(); }
}

const WEBCODECS_BUDGET_MS = 6000;

// Demuxes only the container index and the first keyframe (a few Blob.slice
// reads) and decodes it with the platform's hardware decoder via WebCodecs.
// Tens of milliseconds instead of waiting on a <video> element or FFmpeg WASM.
async function webCodecsVideoThumbnail(file: File, signal: AbortSignal, tile = false): Promise<UploadDerivative> {
    if (signal.aborted) throw aborted();
    if (typeof VideoDecoder === 'undefined') throw new Error('Video decode unsupported');
    const {Input, BlobSource, ALL_FORMATS, CanvasSink} = await import('mediabunny');
    const input = new Input({source: new BlobSource(file), formats: ALL_FORMATS});
    let timer: ReturnType<typeof setTimeout> | undefined;
    let onAbort: (() => void) | undefined;
    const stop = new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error('Video decode unsupported')), WEBCODECS_BUDGET_MS);
        onAbort = () => reject(aborted());
        signal.addEventListener('abort', onAbort, {once: true});
    });
    const work = (async () => {
        const track = await input.getPrimaryVideoTrack();
        if (!track || !await track.canDecode()) throw new Error('Video decode unsupported');
        if (track.displayWidth * track.displayHeight > VIDEO_MAX_FRAME_PIXELS) throw new Error('Video resource guard');
        const start = await track.getFirstTimestamp();
        const duration = await track.computeDuration();
        // The tile is sized by its short edge; the thumbnail by its long edge.
        const landscape = track.displayWidth >= track.displayHeight;
        const sink = new CanvasSink(track, {...(tile ? (landscape ? {height: UPLOAD_TILE_SHORT_EDGE} : {width: UPLOAD_TILE_SHORT_EDGE})
            : (landscape ? {width: UPLOAD_THUMBNAIL_EDGE} : {height: UPLOAD_THUMBNAIL_EDGE})), poolSize: 1});
        const frame = await sink.getCanvas(start + Math.min(1, Math.max(0, duration - start) * .1));
        if (!frame) throw new Error('Video decode unsupported');
        const pixels = await createImageBitmap(frame.canvas);
        try { return await generateUploadSlotThumbnail(pixels, tile); } finally { pixels.close(); }
    })();
    work.catch(() => undefined);
    try { return await Promise.race([work, stop]); }
    finally { clearTimeout(timer); signal.removeEventListener('abort', onAbort!); input.dispose(); }
}

export async function prepareVideoThumbnail(file: File, signal: AbortSignal, tile = false): Promise<{
    thumbnail: UploadDerivative; runtime: 'embedded_video_jpeg' | 'webcodecs_video' | 'native_video' | 'ffmpeg_wasm'; readBytes?: number; readCalls?: number;
}> {
    if (signal.aborted) throw aborted();
    if (file.size <= 0 || file.size > VIDEO_MAX_SOURCE_BYTES) throw new Error('Video resource guard');
    for await (const image of embeddedVideoJpegs(file, signal, VIDEO_MAX_FRAME_PIXELS)) {
        let pixels: ImageBitmap | undefined;
        try {
            pixels = await createImageBitmap(image.blob);
            if (signal.aborted) throw aborted();
            if (pixels.width <= 0 || pixels.height <= 0 || pixels.width * pixels.height > VIDEO_MAX_FRAME_PIXELS) continue;
            const thumbnail = await generateUploadSlotThumbnail(pixels, tile);
            if (signal.aborted) throw aborted();
            return {thumbnail, runtime: 'embedded_video_jpeg', readBytes: image.readBytes, readCalls: image.readCalls};
        } catch {
            if (signal.aborted) throw aborted();
        } finally { pixels?.close(); }
    }
    try { return {thumbnail: await webCodecsVideoThumbnail(file, signal, tile), runtime: 'webcodecs_video'}; }
    catch (error) {
        if (signal.aborted) throw aborted();
        if (error instanceof Error && error.message.includes('resource guard')) throw error;
    }
    try { return {thumbnail: await nativeVideoThumbnail(file, signal, tile), runtime: 'native_video'}; }
    catch (error) {
        if (signal.aborted) throw aborted();
        if (error instanceof Error && error.message.includes('resource guard')) throw error;
        const thumbnail = await wasmVideoThumbnail(file, signal, tile);
        return {thumbnail, runtime: 'ffmpeg_wasm', readBytes: thumbnail.readBytes, readCalls: thumbnail.readCalls};
    }
}
