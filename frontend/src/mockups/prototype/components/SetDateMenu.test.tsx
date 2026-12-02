import React from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const setPhotoDate = vi.fn();
const toast = vi.fn();
vi.mock('../store', () => ({ useStore: () => ({ setPhotoDate, toast }) }));

import SetDateMenu from './SetDateMenu';

const open = (ids: string[], onSaved?: () => void) => {
    render(<SetDateMenu ids={ids} onSaved={onSaved} renderTrigger={(toggle) => <button type="button" onClick={toggle}>Set date</button>} />);
    fireEvent.click(screen.getByRole('button', { name: 'Set date' }));
};

describe('SetDateMenu', () => {
    afterEach(() => { cleanup(); vi.clearAllMocks(); });

    it('will not save until a date is picked', () => {
        open(['a.jpg']);
        const save = screen.getAllByRole('button', { name: 'Set date' }).find((b) => b.className.includes('pt-date-save'))!;
        expect((save as HTMLButtonElement).disabled).toBe(true);
    });

    it('says it is working, then sets the picked date on every selected photo', () => {
        const onSaved = vi.fn();
        open(['a.jpg', 'b.jpg'], onSaved);
        fireEvent.change(screen.getByLabelText('Date taken'), { target: { value: '1998-07-14' } });
        fireEvent.click(screen.getAllByRole('button', { name: 'Set date' }).find((b) => b.className.includes('pt-date-save'))!);
        expect(toast).toHaveBeenCalledWith('Setting the date on 2 photos…');
        expect(setPhotoDate).toHaveBeenCalledWith(['a.jpg', 'b.jpg'], '1998-07-14');
        expect(onSaved).toHaveBeenCalled();
    });
});
