import { describe, expect, it } from 'vitest';
import { UploadBlockSizer, blockBytesForFile, DEFAULT_BLOCK_BYTES, MAX_BLOCK_BYTES, MIN_BLOCK_BYTES } from './uploadBlockSize';

const MB = 1024 * 1024;
const feed = (sizer: UploadBlockSizer, n: number, mbPerSecond: number, bytes = 8 * MB) => {
    for (let i = 0; i < n; i += 1) sizer.report({ bytes, ms: (bytes / MB / mbPerSecond) * 1000, ok: true });
};

describe('UploadBlockSizer', () => {
    it('starts at the 8 MB the uploader always used', () => {
        expect(new UploadBlockSizer().blockBytes()).toBe(DEFAULT_BLOCK_BYTES);
    });

    it('grows one step at a time on a fast link, up to the cap', () => {
        const sizer = new UploadBlockSizer();
        feed(sizer, 4, 10);
        expect(sizer.blockBytes()).toBe(16 * MB);
        feed(sizer, 40, 40, 16 * MB);
        expect(sizer.blockBytes()).toBe(MAX_BLOCK_BYTES);
    });

    it('stays at 8 MB while the speed suits it', () => {
        const sizer = new UploadBlockSizer();
        feed(sizer, 40, 1.6);
        expect(sizer.blockBytes()).toBe(DEFAULT_BLOCK_BYTES);
    });

    it('shrinks on a slow link, down to the floor', () => {
        const sizer = new UploadBlockSizer();
        feed(sizer, 8, 0.4);
        expect(sizer.blockBytes()).toBe(MIN_BLOCK_BYTES);
    });

    it('halves at once on a failure and holds growth for a while', () => {
        const sizer = new UploadBlockSizer(MAX_BLOCK_BYTES, MIN_BLOCK_BYTES, 16 * MB);
        sizer.report({ bytes: 16 * MB, ms: 1000, ok: false });
        expect(sizer.blockBytes()).toBe(8 * MB);
        feed(sizer, 12, 40);
        expect(sizer.blockBytes()).toBe(8 * MB);
        feed(sizer, 40, 40);
        expect(sizer.blockBytes()).toBeGreaterThan(8 * MB);
    });

    it('ignores tiny blocks when judging speed', () => {
        const sizer = new UploadBlockSizer();
        for (let i = 0; i < 20; i += 1) sizer.report({ bytes: 100 * 1024, ms: 5, ok: true });
        expect(sizer.blockBytes()).toBe(DEFAULT_BLOCK_BYTES);
    });

    it('never goes outside the allowed range', () => {
        const sizer = new UploadBlockSizer(8 * MB, MIN_BLOCK_BYTES);
        feed(sizer, 40, 100);
        expect(sizer.blockBytes()).toBe(8 * MB);
    });
});

describe('blockBytesForFile', () => {
    it('keeps the sizer value when connections are shared by many files', () => {
        expect(blockBytesForFile(30 * MB, 16 * MB, 1)).toBe(16 * MB);
    });

    it('splits a file across spare connections', () => {
        expect(blockBytesForFile(30 * MB, 32 * MB, 6)).toBe(5 * MB);
    });

    it('never goes below the floor', () => {
        expect(blockBytesForFile(10 * MB, 32 * MB, 6)).toBe(MIN_BLOCK_BYTES);
    });
});
