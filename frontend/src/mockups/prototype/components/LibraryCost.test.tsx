import React from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ getLibraryCost: vi.fn(), getPlatformLibraryCost: vi.fn() }));
vi.mock('../../../services/libraryClient', () => mocks);

import { formatCost, LibraryCostCard, PlatformLibraryCost } from './LibraryCost';

// Intl puts a non-breaking space in amounts; the DOM matcher normalises it to a plain one.
const money = (amount: number) => formatCost(amount).replace(/\s/g, ' ');

const COST = {
    month: '2026-12', currency: 'SEK', total: 14.73,
    storage: { photos: 2400, originalBytes: 52e9, billedBytes: 54.4e9, cost: 12.51 },
    upload: { photos: 320, bytes: 7.1e9, cost: 0.8 },
    processing: { photos: 320, cost: 0.96 },
};

describe('Library cost estimate', () => {
    afterEach(cleanup);

    it('shows a pending message, then each part and the month total', async () => {
        mocks.getLibraryCost.mockResolvedValue(COST);
        render(<LibraryCostCard />);
        expect(screen.getByText('Estimating costs…')).toBeTruthy();
        expect(await screen.findByText(/2,400 items · 54.4 GB/)).toBeTruthy();
        expect(screen.getByText(/320 items · 7.1 GB this month/)).toBeTruthy();
        expect(screen.getByText(`about ${money(14.73)}`)).toBeTruthy();
        expect(screen.getByText(/not a bill/)).toBeTruthy();
    });

    it('says when the estimate failed instead of showing zero', async () => {
        mocks.getLibraryCost.mockRejectedValue(new Error('Could not estimate costs right now. Please retry shortly.'));
        render(<LibraryCostCard />);
        expect((await screen.findByRole('alert')).textContent).toContain('retry shortly');
    });

    it('rounds tiny amounts up to a readable figure', () => {
        expect(formatCost(0.004)).toBe(`under ${formatCost(0.01)}`);
        expect(formatCost(0)).toBe(formatCost(0, 'SEK'));
    });

    it('gives the admin a one-line figure per library', async () => {
        mocks.getPlatformLibraryCost.mockResolvedValue(COST);
        render(<PlatformLibraryCost libraryId="u4" />);
        expect(screen.getByText('estimating cost…')).toBeTruthy();
        expect(await screen.findByText(`about ${money(14.73)} this month`)).toBeTruthy();
        expect(mocks.getPlatformLibraryCost).toHaveBeenCalledWith('u4');
    });
});
