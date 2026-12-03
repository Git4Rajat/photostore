import React from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ getPlatformLibraries: vi.fn(), getMine: vi.fn(), setLibraryStopped: vi.fn(), getPlatformLibraryCost: vi.fn() }));
const dialogs = vi.hoisted(() => ({ confirmDialog: vi.fn(), promptDialog: vi.fn() }));
vi.mock('../../../services/libraryClient', () => mocks);
vi.mock('../../../components/shared/dialogs', () => dialogs);

import AdminPage, { PlatformAdminMenuItem } from './AdminPage';

const LIBRARIES = [
    {
        libraryId: 'owner', name: 'Verma family', ownerUserId: 'owner', ownerEmail: 'owner@example.test', createdAt: 1_700_000_000,
        members: [
            { userId: 'owner', email: 'owner@example.test', isOwner: true, joinedAt: 1_700_000_000 },
            { userId: 'u2', email: 'asha@example.test', isOwner: false, joinedAt: 1_700_100_000 },
        ],
    },
    {
        libraryId: 'u3', name: '', ownerUserId: 'u3', ownerEmail: 'dev@example.test', createdAt: 0,
        members: [{ userId: 'u3', email: 'dev@example.test', isOwner: true, joinedAt: 0 }],
    },
];

describe('All libraries', () => {
    beforeEach(() => {
        mocks.getPlatformLibraries.mockReset();
        mocks.getMine.mockReset().mockResolvedValue({ libraries: [{ libraryId: 'owner' }] });
        mocks.setLibraryStopped.mockReset();
        mocks.getPlatformLibraryCost.mockReset().mockResolvedValue({ total: 12.4, currency: 'SEK' });
        dialogs.confirmDialog.mockReset();
        dialogs.promptDialog.mockReset();
    });
    afterEach(cleanup);

    it('lists every library with its owner and members, and filters by email', async () => {
        mocks.getPlatformLibraries.mockResolvedValue(LIBRARIES);
        render(<AdminPage />);
        expect(screen.getByText('Loading libraries…')).toBeTruthy();
        expect(await screen.findByText('2 libraries · 2 owners')).toBeTruthy();
        expect(screen.getByText('Verma family')).toBeTruthy();
        expect(screen.getByText('Untitled library')).toBeTruthy();
        // Members show only once a row is opened.
        expect(screen.queryByText('asha@example.test')).toBeNull();
        fireEvent.click(screen.getByRole('button', { name: /Verma family, show members/ }));
        expect(screen.getByText('asha@example.test')).toBeTruthy();
        fireEvent.change(screen.getByLabelText('Search libraries'), { target: { value: 'ASHA' } });
        expect(screen.queryByText('Untitled library')).toBeNull();
        expect(screen.getByText('Verma family')).toBeTruthy();
        fireEvent.change(screen.getByLabelText('Search libraries'), { target: { value: 'nobody' } });
        expect(screen.getByText('No libraries match.')).toBeTruthy();
    });

    it('shows the server error instead of an empty list', async () => {
        mocks.getPlatformLibraries.mockRejectedValue(new Error('Administrator privileges are required.'));
        render(<AdminPage />);
        expect(await screen.findByRole('alert')).toHaveProperty('textContent', 'Administrator privileges are required.');
        expect(screen.queryByText('No libraries yet.')).toBeNull();
    });

    it('offers the menu entry only to the platform admin', async () => {
        mocks.getMine.mockResolvedValue({ isPlatformAdmin: false });
        const { container } = render(<PlatformAdminMenuItem onOpen={() => {}} />);
        await Promise.resolve();
        expect(container.textContent).toBe('');
        cleanup();
        mocks.getMine.mockResolvedValue({ isPlatformAdmin: true });
        const onOpen = vi.fn();
        render(<PlatformAdminMenuItem onOpen={onOpen} />);
        fireEvent.click(await screen.findByText('All libraries'));
        expect(onOpen).toHaveBeenCalled();
    });

    it('asks once, shows progress, then dims the row with Resume', async () => {
        mocks.getPlatformLibraries.mockResolvedValue(LIBRARIES);
        dialogs.confirmDialog.mockResolvedValue(true);
        let finish: (value: unknown) => void = () => {};
        mocks.setLibraryStopped.mockReturnValue(new Promise((resolve) => { finish = resolve; }));
        render(<AdminPage />);
        await screen.findByText('Untitled library');
        // The admin's own library has no Stop.
        expect(screen.getAllByRole('button', { name: 'Stop…' })).toHaveLength(1);
        fireEvent.click(screen.getByRole('button', { name: 'Stop…' }));
        expect(await screen.findByText('Stopping…')).toBeTruthy();
        expect(dialogs.confirmDialog.mock.calls[0][0].message).toContain('Nothing is removed');
        expect(mocks.setLibraryStopped).toHaveBeenCalledWith('u3', true, '');
        await act(async () => { finish({ suspendedAt: 1_700_000_000, suspendedBy: 'owner', reason: '' }); });
        expect(screen.getByText('Stopped')).toBeTruthy();
        expect(screen.getByText('2 libraries · 2 owners · 1 stopped')).toBeTruthy();
        expect(screen.getByRole('button', { name: 'Resume' })).toBeTruthy();
        // No reason was given, so nothing but the date is shown (never a raw value).
        expect(screen.queryByText(/Invalid/)).toBeNull();
    });

    it('shows a stored reason as a sentence, and ignores a non-text one', async () => {
        const stopped = (reason: unknown) => [{ ...LIBRARIES[1], suspension: { suspendedAt: 1_700_000_000, suspendedBy: 'owner', reason } }];
        mocks.getPlatformLibraries.mockResolvedValue(stopped('Unpaid invoice'));
        render(<AdminPage />);
        expect(await screen.findByText('Unpaid invoice.')).toBeTruthy();
        cleanup();
        mocks.getPlatformLibraries.mockResolvedValue(stopped({ code: 'Invalid' }));
        render(<AdminPage />);
        await screen.findByText('Stopped');
        expect(screen.queryByText(/Invalid|object/)).toBeNull();
    });

    it('does nothing when the Stop dialog is cancelled', async () => {
        mocks.getPlatformLibraries.mockResolvedValue(LIBRARIES);
        dialogs.confirmDialog.mockResolvedValue(false);
        render(<AdminPage />);
        fireEvent.click(await screen.findByRole('button', { name: 'Stop…' }));
        await act(async () => {});
        expect(mocks.setLibraryStopped).not.toHaveBeenCalled();
    });
});
