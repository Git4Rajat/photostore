import { describe, expect, it } from 'vitest';
import { UploadLaneController } from './uploadLaneController';

const MB = 1024 * 1024;

const harness = (initial: number, max = 20, min = 1) => {
    let t = 0;
    const controller = new UploadLaneController(() => t);
    controller.start(initial, max, min);
    // One window of steady goodput: files of 10 MB spread over 20 s.
    const window = (mbPerSecond: number, seconds = 20) => {
        const files = Math.max(1, Math.round((mbPerSecond * seconds) / 10));
        for (let i = 0; i < files; i += 1) {
            t += (seconds * 1000) / files;
            controller.report({ bytes: 10 * MB, ok: true });
        }
    };
    return { controller, window, advance: (ms: number) => { t += ms; } };
};

describe('UploadLaneController', () => {
    it('starts at the count it is given, inside the limits', () => {
        expect(harness(3).controller.lanes()).toBe(3);
        expect(harness(50, 20).controller.lanes()).toBe(20);
        expect(harness(0, 20, 2).controller.lanes()).toBe(2);
    });

    it('adds lanes while more lanes keep raising the throughput', () => {
        const { controller, window } = harness(4);
        window(10);
        expect(controller.lanes()).toBe(5);
        window(14);
        expect(controller.lanes()).toBeGreaterThan(5);
        const before = controller.lanes();
        window(20);
        expect(controller.lanes()).toBeGreaterThan(before);
    });

    it('goes back one step when the extra lanes gained nothing, then waits before probing again', () => {
        const { controller, window } = harness(8);
        window(10);
        expect(controller.lanes()).toBe(10);
        window(10.2);
        expect(controller.lanes()).toBe(8);
        for (let i = 0; i < 4; i += 1) {
            window(10);
            expect(controller.lanes()).toBe(8);
        }
        window(10);
        expect(controller.lanes()).toBe(10);
    });

    it('never goes above the maximum', () => {
        const { controller, window } = harness(18, 20);
        for (let i = 1; i <= 12; i += 1) window(10 * i);
        expect(controller.lanes()).toBe(20);
    });

    it('drops one lane on a failed block and ignores the rest of the same event', () => {
        const { controller, window } = harness(6);
        window(10);
        const raised = controller.lanes();
        controller.report({ bytes: 8 * MB, ok: false });
        expect(controller.lanes()).toBe(raised - 1);
        controller.report({ bytes: 8 * MB, ok: false });
        controller.report({ bytes: 8 * MB, ok: false });
        expect(controller.lanes()).toBe(raised - 1);
    });

    it('does not probe upward for a few windows after a failure', () => {
        const { controller, window } = harness(6);
        controller.report({ bytes: 8 * MB, ok: false });
        const after = controller.lanes();
        for (let i = 0; i < 4; i += 1) {
            window(10);
            expect(controller.lanes()).toBe(after);
        }
    });

    it('never goes below the minimum', () => {
        const { controller, advance } = harness(2, 20, 2);
        for (let i = 0; i < 5; i += 1) {
            advance(20_000);
            controller.report({ bytes: 1, ok: false });
        }
        expect(controller.lanes()).toBe(2);
    });

    it('sheds half the lanes when the throughput collapses', () => {
        const { controller, window } = harness(8, 8);
        window(20);
        window(20);
        expect(controller.lanes()).toBe(8);
        window(5);
        expect(controller.lanes()).toBe(4);
    });

    it('keeps collecting when a window carries too few bytes to judge', () => {
        const { controller, advance } = harness(4);
        advance(25_000);
        controller.report({ bytes: 1 * MB, ok: true });
        expect(controller.lanes()).toBe(4);
        advance(40_000);
        controller.report({ bytes: 1 * MB, ok: true });
        expect(controller.lanes()).toBe(5);
    });

    it('tells the listener when the count changes', () => {
        const { controller, window } = harness(4);
        let calls = 0;
        controller.onChange(() => { calls += 1; });
        window(10);
        expect(calls).toBe(1);
    });
});
