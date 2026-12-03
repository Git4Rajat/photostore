import { describe, expect, it } from 'vitest';
import { REPAIRS, REPAIR_GROUPS, confirmCopy, describeHistoryEntry, indexPill } from './toolsCatalog';

describe('indexPill', () => {
    it('reads Ready, Working, Out of date and Not built, and Checking before the first answer', () => {
        expect(indexPill({ ready: true, dirty: false }, true, false)).toEqual({ tone: 'ok', text: 'Ready' });
        expect(indexPill({ ready: true, dirty: true }, true, false)).toEqual({ tone: 'bad', text: 'Out of date' });
        expect(indexPill(undefined, true, false)).toEqual({ tone: 'bad', text: 'Not built' });
        expect(indexPill({ ready: true, dirty: true }, true, true)).toEqual({ tone: 'run', text: 'Working' });
        expect(indexPill(undefined, false, false).text).toBe('Checking');
    });
});

describe('repair catalog', () => {
    it('keeps all eleven button actions in the five groups, with only Clean-up dangerous', () => {
        expect(REPAIR_GROUPS).toEqual(['Photos and videos', 'Search', 'People and faces', 'Check specific photos', 'Clean-up']);
        expect(REPAIRS).toHaveLength(11);
        expect(REPAIRS.filter((r) => r.danger).map((r) => r.group)).toEqual(['Clean-up']);
    });
});

describe('confirmCopy', () => {
    const backfill = REPAIRS.find((r) => r.id === 'backfill')!;
    it('says what, how many, how long and that it cannot be stopped', () => {
        const copy = confirmCopy(backfill, 9000, 'Verma family');
        expect(copy.title).toBe('Re-run everything?');
        expect(copy.confirmLabel).toBe('Re-run everything');
        expect(copy.message).toContain('9,000 photos in Verma family');
        expect(copy.message).toContain('roughly 2 hours');
        expect(copy.message).toContain('cannot be stopped');
    });
    it('does not invent a count when the library size is unknown', () => {
        expect(confirmCopy(backfill, null, '').message).toContain('This can take a few minutes');
    });
});

describe('describeHistoryEntry', () => {
    const now = new Date('2026-12-03T15:00:00');
    it('names a re-run on photos, with its steps, time and a Done pill', () => {
        const row = describeHistoryEntry({ action: 'reprocess', steps: ['OCR', 'Faces'], filenameCount: 3, outcome: 'success', createdAt: '2026-12-03T14:08:00' }, now);
        expect(row.title).toBe('Re-run · 3 photos');
        expect(row.sub).toBe('Text in photos, Faces · Today 14:08');
        expect(row.pill?.text).toBe('Done');
    });
    it('puts the reason in a sentence for a failure and renames old action names', () => {
        const row = describeHistoryEntry({ action: 'Backfill', steps: ['Backfill'], outcome: 'failed', detail: 'The server did not answer.', createdAt: '2026-12-02T09:41:00' }, now);
        expect(row.title).toBe('Re-run everything');
        expect(row.sub).toBe('Yesterday 09:41 · The server did not answer.');
        expect(row.pill).toEqual({ tone: 'bad', text: 'Failed' });
    });
    it('has no pill when the outcome was never recorded', () => {
        expect(describeHistoryEntry({ action: 'Fix face counts' }, now).pill).toBeNull();
    });
});
