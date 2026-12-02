// How many files the uploader works on at once.
//
// The starting count is a guess made before the first byte moves (browserAiShared's profile).
// This follows the bytes actually committed instead: it adds lanes while more lanes keep raising
// the throughput, undoes a step that gained nothing, and sheds lanes when blocks fail or the
// link slows a lot (a phone changing network, a VPN switching on). It only decides a count; the
// uploader starts workers when the count rises and lets a worker stop after its file when the
// count falls, so no transfer is cut.
//
// Large files do not need it to move up: each lane splits the 6-connection budget, so the total in
// flight stays the same. The gain is on small files, where a lane spends most of its time on
// round trips, and the loss it avoids is too many files held open on a slow or failing link.

const MB = 1024 * 1024;

const WINDOW_MS = 20_000;
// A window with fewer bytes than this says little (a few small files); it keeps collecting.
const MIN_WINDOW_BYTES = 4 * MB;
const MAX_WINDOW_MS = 60_000;
// Throughput must rise this much for a step up to count as a gain.
const GAIN = 1.05;
// Throughput below this share of the recent steady value means the link slowed.
const COLLAPSE = 0.5;
// After a step down or an undone step up, wait this many windows before probing again.
const HOLD_WINDOWS = 4;
// Failures inside this long after a step down belong to the same event.
const FAILURE_SETTLE_MS = 10_000;

export interface LaneSample {
    bytes: number;
    ok: boolean;
}

type Action = 'none' | 'up' | 'down';

export class UploadLaneController {
    private count = 1;
    private minLanes = 1;
    private maxLanes = 1;
    private windowStart = 0;
    private windowBytes = 0;
    private lastGoodput: number | null = null;
    private steadyGoodput: number | null = null;
    private lastAction: Action = 'none';
    private previousCount = 1;
    private hold = 0;
    private lastDownAt = Number.NEGATIVE_INFINITY;
    private listener: (() => void) | null = null;

    constructor(private readonly now: () => number = () => Date.now()) {}

    start(initial: number, max: number, min = 1): void {
        this.minLanes = Math.max(1, min);
        this.maxLanes = Math.max(this.minLanes, max);
        this.count = Math.min(this.maxLanes, Math.max(this.minLanes, initial));
        this.previousCount = this.count;
        this.windowStart = this.now();
        this.windowBytes = 0;
        this.lastGoodput = null;
        this.steadyGoodput = null;
        this.lastAction = 'none';
        this.hold = 0;
        this.lastDownAt = Number.NEGATIVE_INFINITY;
        this.listener = null;
    }

    onChange(listener: (() => void) | null): void {
        this.listener = listener;
    }

    /** Lifts the count to at least `lanes` (a better starting guess); never lowers it. */
    raiseTo(lanes: number): void {
        const next = Math.min(this.maxLanes, lanes);
        if (next <= this.count) return;
        this.previousCount = next;
        this.lastGoodput = null;
        this.steadyGoodput = null;
        this.lastAction = 'none';
        this.windowStart = this.now();
        this.windowBytes = 0;
        this.set(next);
    }

    lanes(): number {
        return this.count;
    }

    report(sample: LaneSample): void {
        if (!sample.ok) {
            // One bad connection fails every block in flight at once; that is one step, not many.
            if (this.now() - this.lastDownAt < FAILURE_SETTLE_MS) return;
            this.stepDown(this.count - 1);
            return;
        }
        this.windowBytes += sample.bytes;
        this.evaluate();
    }

    private evaluate(): void {
        const elapsed = this.now() - this.windowStart;
        if (elapsed < WINDOW_MS) return;
        if (this.windowBytes < MIN_WINDOW_BYTES && elapsed < MAX_WINDOW_MS) return;
        const goodput = this.windowBytes / (elapsed / 1000);
        this.windowStart = this.now();
        this.windowBytes = 0;

        if (this.lastAction === 'up') {
            if (this.lastGoodput !== null && goodput >= this.lastGoodput * GAIN) {
                this.steadyGoodput = goodput;
                this.lastGoodput = goodput;
                this.stepUp(goodput);
            } else {
                // The extra lanes did not help: go back and wait before trying again.
                this.set(this.previousCount);
                this.hold = HOLD_WINDOWS;
                this.lastAction = 'none';
                this.lastGoodput = null;
                this.steadyGoodput = null;
            }
            return;
        }

        if (this.steadyGoodput !== null && goodput < this.steadyGoodput * COLLAPSE && this.count > this.minLanes) {
            this.set(Math.max(this.minLanes, Math.ceil(this.count / 2)));
            this.hold = HOLD_WINDOWS;
            this.lastAction = 'down';
            this.lastGoodput = null;
            this.steadyGoodput = goodput;
            return;
        }
        this.steadyGoodput = this.steadyGoodput === null ? goodput : (this.steadyGoodput + goodput) / 2;
        this.lastAction = 'none';
        if (this.hold > 0) {
            this.hold -= 1;
            return;
        }
        this.stepUp(goodput);
    }

    private stepUp(goodput: number): void {
        if (this.count >= this.maxLanes) {
            this.lastAction = 'none';
            return;
        }
        this.previousCount = this.count;
        this.lastGoodput = goodput;
        this.lastAction = 'up';
        this.set(Math.min(this.maxLanes, this.count + Math.max(1, Math.ceil(this.count * 0.25))));
    }

    private stepDown(next: number): void {
        const target = Math.max(this.minLanes, next);
        const changed = target !== this.count;
        this.hold = HOLD_WINDOWS;
        this.lastAction = 'down';
        this.lastGoodput = null;
        this.steadyGoodput = null;
        this.lastDownAt = this.now();
        this.windowStart = this.now();
        this.windowBytes = 0;
        if (changed) this.set(target);
    }

    private set(next: number): void {
        if (next === this.count) return;
        this.count = next;
        this.listener?.();
    }
}
