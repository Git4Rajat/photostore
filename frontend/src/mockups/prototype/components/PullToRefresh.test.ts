import { describe, expect, it } from 'vitest';
import { rubberBand } from './PullToRefresh';

describe('rubberBand', () => {
    it('is zero for no or upward pull', () => {
        expect(rubberBand(0)).toBe(0);
        expect(rubberBand(-40)).toBe(0);
    });
    it('resists: always less than the finger, and never past the maximum', () => {
        for (const dy of [10, 50, 120, 400, 5000]) {
            expect(rubberBand(dy)).toBeLessThan(dy);
            expect(rubberBand(dy)).toBeLessThan(150);
        }
    });
    it('is monotonic with diminishing returns', () => {
        const a = rubberBand(100) - rubberBand(50);
        const b = rubberBand(250) - rubberBand(200);
        expect(rubberBand(200)).toBeGreaterThan(rubberBand(100));
        expect(b).toBeLessThan(a);
    });
});
