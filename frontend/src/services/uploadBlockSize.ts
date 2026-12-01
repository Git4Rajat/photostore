// How large the blocks of the next file should be.
//
// Every block (and every single-put file) costs a Blob write plus a CORS preflight, so on a fast
// link small blocks only add requests. On a slow or lossy link a big block is slow to retry and
// keeps a connection busy for a long time. The size that suits the link is the one that takes a
// few seconds per connection, so it follows the speed measured on the blocks already sent.
// It starts at the 8 MB the uploader has always used and moves one power of two at a time.

const MB = 1024 * 1024;

export const DEFAULT_BLOCK_BYTES = 8 * MB;
export const MIN_BLOCK_BYTES = 4 * MB;
// 6 connections x 32 MB keeps under 200 MB of file slices in flight.
export const MAX_BLOCK_BYTES = 32 * MB;

// A block should keep its connection busy about this long. A dropped connection (a phone changing
// network) resends about half a block on every connection, so shorter blocks lose less time, while
// longer ones need fewer requests. 5 s is where the two measurements (2026-12-01, 10 and 50 Mbit/s
// with connection resets) put a cheap request count and a resend cost of a few seconds.
const TARGET_BLOCK_SECONDS = 5;
// Blocks smaller than this say little about link speed (they end inside TCP slow start).
const MIN_SAMPLE_BYTES = 1 * MB;
const SAMPLES_PER_DECISION = 4;
// The measured size must be this far from the current one before the size moves.
const HYSTERESIS = 1.5;
// After a failure, hold growth for this many samples.
const GROWTH_HOLD_SAMPLES = 24;
const EWMA_WEIGHT = 0.3;

export interface BlockSample {
    bytes: number;
    ms: number;
    ok: boolean;
}

export class UploadBlockSizer {
    private size: number;
    private perConnectionBps: number | null = null;
    private sinceDecision = 0;
    private growthHold = 0;

    constructor(
        private readonly maxBytes = MAX_BLOCK_BYTES,
        private readonly minBytes = MIN_BLOCK_BYTES,
        initialBytes = DEFAULT_BLOCK_BYTES,
    ) {
        this.size = Math.min(maxBytes, Math.max(minBytes, initialBytes));
    }

    blockBytes(): number {
        return this.size;
    }

    report(sample: BlockSample): void {
        if (!sample.ok) {
            this.size = Math.max(this.minBytes, Math.floor(this.size / 2));
            this.growthHold = GROWTH_HOLD_SAMPLES;
            this.sinceDecision = 0;
            return;
        }
        if (this.growthHold > 0) this.growthHold -= 1;
        if (sample.bytes < MIN_SAMPLE_BYTES || !(sample.ms > 0)) return;
        const bps = sample.bytes / (sample.ms / 1000);
        this.perConnectionBps = this.perConnectionBps === null ? bps : this.perConnectionBps * (1 - EWMA_WEIGHT) + bps * EWMA_WEIGHT;
        this.sinceDecision += 1;
        if (this.sinceDecision < SAMPLES_PER_DECISION) return;
        this.sinceDecision = 0;
        const wanted = this.perConnectionBps * TARGET_BLOCK_SECONDS;
        if (wanted >= this.size * HYSTERESIS && this.growthHold === 0) {
            this.size = Math.min(this.maxBytes, this.size * 2);
        } else if (wanted * HYSTERESIS <= this.size) {
            this.size = Math.max(this.minBytes, Math.floor(this.size / 2));
        }
    }
}

// Few files in flight means spare connections: split so each can carry a part of the file.
export const blockBytesForFile = (fileBytes: number, sizerBytes: number, blockConcurrency: number): number => {
    if (blockConcurrency <= 1) return sizerBytes;
    const share = Math.ceil(fileBytes / blockConcurrency / MB) * MB;
    return Math.min(sizerBytes, Math.max(MIN_BLOCK_BYTES, share));
};
