import React, { useEffect, useRef } from 'react';
import { createPortal } from 'react-dom';
import { CloseGlyph as XMarkIcon } from './RedesignIcons';

/**
 * iOS-style modal sheet: rises from the bottom on phones, a centred dialog on
 * larger screens. Portalled to <body> so it escapes any `.card-glass`/overflow
 * ancestors (whose backdrop-filter/clipping would otherwise trap a fixed child),
 * dims the background, traps Escape, and restores focus to the trigger on close.
 */
export const BottomSheet: React.FC<{
    open: boolean;
    onClose: () => void;
    title?: string;
    children: React.ReactNode;
    /** Optional sticky content directly under the title (e.g. a search field). */
    header?: React.ReactNode;
    labelledBy?: string;
    /** On desktops, hang the sheet from this control as a popover instead of centring it. */
    anchorRef?: React.RefObject<HTMLElement | null>;
}> = ({ open, onClose, title, children, header, anchorRef }) => {
    const sheetRef = useRef<HTMLDivElement | null>(null);
    const restoreFocusRef = useRef<HTMLElement | null>(null);
    // Callers pass inline arrows; depending on onClose directly would rerun the
    // effect on every parent render (each keystroke), bouncing focus out of the
    // field and dismissing the phone keyboard.
    const onCloseRef = useRef(onClose);
    onCloseRef.current = onClose;

    useEffect(() => {
        if (!open) return undefined;
        restoreFocusRef.current = (document.activeElement as HTMLElement) ?? null;
        const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onCloseRef.current(); };
        document.addEventListener('keydown', onKey);
        // Focus the first focusable control (the search field / first row) so the
        // sheet is operable by keyboard and announced by screen readers.
        const first = sheetRef.current?.querySelector<HTMLElement>(
            'input, button:not([disabled]), [href], select, textarea',
        );
        (first ?? sheetRef.current)?.focus();
        return () => {
            document.removeEventListener('keydown', onKey);
            const el = restoreFocusRef.current;
            if (el && typeof el.focus === 'function' && document.contains(el)) el.focus();
        };
    }, [open]);

    if (!open) return null;

    // Read when rendering: the popover only needs to sit right when it opens or re-renders.
    const anchor = window.matchMedia?.('(min-width: 621px)').matches ? anchorRef?.current?.getBoundingClientRect() : undefined;
    let popover: React.CSSProperties | undefined;
    let raised = false;
    if (anchor) {
        const width = Math.min(372, window.innerWidth - 16);
        const left = Math.max(8, Math.min(anchor.left + anchor.width / 2 - width / 2, window.innerWidth - width - 8));
        // A short window lifts the popover over its button instead of squeezing it under.
        const top = Math.min(anchor.bottom + 12, Math.max(12, window.innerHeight - 532));
        raised = top < anchor.bottom + 12;
        popover = { left, top, width, maxHeight: window.innerHeight - top - 12, '--pt-caret': `${anchor.left + anchor.width / 2 - left}px` } as React.CSSProperties;
    }

    return createPortal(
        <div className={`pt-sheet-overlay${popover ? ` pop${raised ? ' raised' : ''}` : ''}`} onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
            <div
                ref={sheetRef}
                className="pt-sheet"
                style={popover}
                role="dialog"
                aria-modal="true"
                aria-label={title}
                tabIndex={-1}
            >
                <div className="pt-sheet-head">
                    <span className="pt-sheet-grip" aria-hidden="true" />
                    {title && <h2 className="pt-sheet-title">{title}</h2>}
                    <button type="button" className="pt-sheet-close" onClick={onClose} aria-label="Close">
                        <XMarkIcon />
                    </button>
                </div>
                {header && <div className="pt-sheet-header">{header}</div>}
                <div className="pt-sheet-body">{children}</div>
            </div>
        </div>,
        document.body,
    );
};

export default BottomSheet;
