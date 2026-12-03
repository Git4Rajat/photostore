import React, { useEffect, useState } from 'react';
import { useStore } from './store';
import { READ_ONLY_MESSAGE, useReadOnly } from './readOnlyState';

/**
 * Mounted once in the app shell. While stopped it marks every `data-ro` control aria-disabled and
 * swallows their clicks (showing the reason), so no control needs its own check.
 */
export const ReadOnlyGuard: React.FC = () => {
    const readOnly = useReadOnly();
    const { toast } = useStore();
    const [tip, setTip] = useState<{ left: number; top: number } | null>(null);
    useEffect(() => {
        const shell = document.querySelector('.pt-shell');
        if (!readOnly || !shell) return undefined;
        const mark = () => {
            shell.querySelectorAll('[data-ro]:not([aria-disabled])').forEach((el) => el.setAttribute('aria-disabled', 'true'));
        };
        mark();
        const observer = new MutationObserver(mark);
        observer.observe(shell, { childList: true, subtree: true });
        const block = (event: Event) => {
            const target = (event.target as Element | null)?.closest?.('[data-ro]');
            if (!target) return;
            event.preventDefault();
            event.stopPropagation();
            if (event.type === 'click') toast(READ_ONLY_MESSAGE);
        };
        // Hover/focus tip (phones get the toast on tap instead).
        const show = (event: Event) => {
            const el = (event.target as Element | null)?.closest?.('[data-ro]');
            if (!el) return;
            const r = el.getBoundingClientRect();
            setTip({ left: Math.max(8, Math.min(window.innerWidth - 238, r.right - 230)), top: r.bottom + 6 });
        };
        const hide = () => setTip(null);
        document.addEventListener('pointerover', show, true);
        document.addEventListener('focusin', show, true);
        document.addEventListener('pointerout', hide, true);
        document.addEventListener('focusout', hide, true);
        document.addEventListener('click', block, true);
        document.addEventListener('submit', block, true);
        return () => {
            observer.disconnect();
            document.removeEventListener('pointerover', show, true);
            document.removeEventListener('focusin', show, true);
            document.removeEventListener('pointerout', hide, true);
            document.removeEventListener('focusout', hide, true);
            setTip(null);
            document.removeEventListener('click', block, true);
            document.removeEventListener('submit', block, true);
            shell.querySelectorAll('[data-ro][aria-disabled]').forEach((el) => el.removeAttribute('aria-disabled'));
        };
    }, [readOnly, toast]);
    if (!readOnly || !tip) return null;
    return <div className="pt-ro-tip" role="tooltip" style={{ left: tip.left, top: tip.top }}><b>Read-only for now</b>The administrator stopped this library.</div>;
};
