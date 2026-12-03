import React from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const toast = vi.hoisted(() => vi.fn());
vi.mock('./store', () => ({ useStore: () => ({ toast }) }));

import { ReadOnlyGuard } from './readOnly';
import { READ_ONLY_MESSAGE, setReadOnly } from './readOnlyState';

const Harness: React.FC<{ onClick: () => void }> = ({ onClick }) => (
    <div className="pt-shell">
        <button type="button" data-ro="" onClick={onClick}>Upload</button>
        <button type="button" onClick={onClick}>Info</button>
        <ReadOnlyGuard />
    </div>
);

describe('Read-only guard', () => {
    afterEach(() => { cleanup(); act(() => setReadOnly(false)); toast.mockClear(); });

    it('lets every control work while the library runs', () => {
        const onClick = vi.fn();
        render(<Harness onClick={onClick} />);
        fireEvent.click(screen.getByText('Upload'));
        expect(onClick).toHaveBeenCalledTimes(1);
        expect(screen.getByText('Upload').getAttribute('aria-disabled')).toBeNull();
    });

    it('stops locked controls, says why, and leaves browsing controls alone', () => {
        const onClick = vi.fn();
        render(<Harness onClick={onClick} />);
        act(() => setReadOnly(true));
        expect(screen.getByText('Upload').getAttribute('aria-disabled')).toBe('true');
        fireEvent.click(screen.getByText('Upload'));
        expect(onClick).not.toHaveBeenCalled();
        expect(toast).toHaveBeenCalledWith(READ_ONLY_MESSAGE);
        fireEvent.click(screen.getByText('Info'));
        expect(onClick).toHaveBeenCalledTimes(1);
    });

    it('shows the reason on hover and unlocks again on Resume', () => {
        render(<Harness onClick={() => undefined} />);
        act(() => setReadOnly(true));
        fireEvent.pointerOver(screen.getByText('Upload'));
        expect(screen.getByRole('tooltip').textContent).toContain('The administrator stopped this library.');
        act(() => setReadOnly(false));
        expect(screen.queryByRole('tooltip')).toBeNull();
        expect(screen.getByText('Upload').getAttribute('aria-disabled')).toBeNull();
    });
});
