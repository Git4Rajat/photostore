import React, { useState } from 'react';
import { Menu } from './bits';
import { useStore } from '../store';

const today = (): string => {
    const now = new Date();
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
};

export const DateForm: React.FC<{ ids: string[]; initial?: string; close: () => void; onSaved?: () => void }> = ({ ids, initial, close, onSaved }) => {
    const { setPhotoDate, toast } = useStore();
    const [value, setValue] = useState(initial || '');
    const save = () => {
        if (!value) return;
        toast(ids.length === 1 ? 'Saving date…' : `Setting the date on ${ids.length} photos…`);
        setPhotoDate(ids, value);
        close();
        onSaved?.();
    };
    return (
        <div className="pt-fm-menu pt-date-form">
            <label>
                <span>Date taken for {ids.length > 1 ? `${ids.length} photos` : 'this photo'}</span>
                <input type="date" aria-label="Date taken" value={value} max={today()} min="1900-01-01"
                    onChange={(e) => setValue(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter') save(); }} />
            </label>
            <button type="button" className="pt-date-save" disabled={!value} onClick={save}>Set date</button>
        </div>
    );
};

/**
 * A popover that gives photos a capture date by hand. Scans and downloads carry none, so the
 * gallery lists them last as Undated until someone dates them here. The caller renders the trigger.
 */
const SetDateMenu: React.FC<{
    ids: string[];
    renderTrigger: (toggle: () => void, open: boolean) => React.ReactNode;
    align?: 'left' | 'right';
    initial?: string;
    onSaved?: () => void;
}> = ({ ids, renderTrigger, align = 'right', initial, onSaved }) => (
    <Menu align={align} renderTrigger={renderTrigger}>
        {(close) => <DateForm ids={ids} initial={initial} close={close} onSaved={onSaved} />}
    </Menu>
);

export default SetDateMenu;
