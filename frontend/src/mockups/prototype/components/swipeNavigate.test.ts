import { describe, expect, it } from 'vitest';
import { commitsSwipe, dragOffset, lockAxis } from './swipeNavigate';

describe('swipeNavigate', () => {
    it('waits for movement, then locks the dominant axis', () => {
        expect(lockAxis(3, 2)).toBeNull();
        expect(lockAxis(20, 5)).toBe('x');
        expect(lockAxis(5, -20)).toBe('y');
    });
    it('commits on distance or on a fast flick, never without a neighbour', () => {
        expect(commitsSwipe(-120, 600, 400, true)).toBe(true);
        expect(commitsSwipe(-60, 600, 400, true)).toBe(false);
        expect(commitsSwipe(-60, 100, 400, true)).toBe(true);
        expect(commitsSwipe(-10, 5, 400, true)).toBe(false);
        expect(commitsSwipe(-300, 100, 400, false)).toBe(false);
    });
    it('uses a quarter of a narrow stage as the distance', () => {
        expect(commitsSwipe(-90, 900, 320, true)).toBe(true);
        expect(commitsSwipe(-70, 900, 320, true)).toBe(false);
    });
    it('resists dragging past the ends', () => {
        expect(dragOffset(100, true)).toBe(100);
        expect(dragOffset(100, false)).toBeLessThan(50);
    });
});
