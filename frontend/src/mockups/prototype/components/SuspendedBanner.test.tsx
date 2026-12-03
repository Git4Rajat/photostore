import React from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ getMine: vi.fn() }));
vi.mock('../../../services/libraryClient', () => mocks);

import SuspendedBanner from './SuspendedBanner';
import { isReadOnly } from '../readOnlyState';

describe('Stopped library banner', () => {
    afterEach(cleanup);

    it('tells members the library is read-only while it is stopped', async () => {
        mocks.getMine.mockResolvedValue({ suspendedAt: 1_700_000_000 });
        render(<SuspendedBanner />);
        expect(await screen.findByText('Read-only for now.')).toBeTruthy();
        expect(isReadOnly()).toBe(true);
    });

    it('stays hidden for a running library', async () => {
        mocks.getMine.mockResolvedValue({ suspendedAt: 0 });
        const { container } = render(<SuspendedBanner />);
        await Promise.resolve();
        expect(container.textContent).toBe('');
    });
});
