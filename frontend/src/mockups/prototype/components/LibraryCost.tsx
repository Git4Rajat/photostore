import React, { useEffect, useState } from 'react';
import * as library from '../../../services/libraryClient';
import { formatBytes } from './DownloadLibrary';
import { Spinner } from './bits';

/** "12.40 kr"-style amount; anything above zero but under a cent reads "under 0.01 kr". */
export const formatCost = (amount: number, currency = 'SEK'): string => {
    if (amount > 0 && amount < 0.01) return `under ${formatCost(0.01, currency)}`;
    return new Intl.NumberFormat(undefined, { style: 'currency', currency, minimumFractionDigits: 2 }).format(amount);
};

const items = (count: number): string => `${count.toLocaleString()} ${count === 1 ? 'item' : 'items'}`;

const monthName = (month: string): string => {
    const [year, mon] = month.split('-').map(Number);
    return year && mon ? new Date(Date.UTC(year, mon - 1, 1)).toLocaleDateString(undefined, { month: 'long', year: 'numeric', timeZone: 'UTC' }) : 'This month';
};

/** The owner's breakdown on Library and sharing. */
export const LibraryCostCard: React.FC = () => {
    const [cost, setCost] = useState<library.LibraryCost | null>(null);
    const [error, setError] = useState('');

    useEffect(() => {
        let live = true;
        library.getLibraryCost()
            .then((value) => { if (live) setCost(value); })
            .catch((err) => { if (live) setError(err instanceof Error ? err.message : 'Could not estimate costs.'); });
        return () => { live = false; };
    }, []);

    return (
        <section className="pt-cost-section" aria-label="Cost this month">
            <h2 className="pt-section-label">Cost this month</h2>
            <div className="pt-list pt-cost">
                {!cost && !error && <Spinner label="Estimating costs…" center={false} />}
                {error && <p className="pt-page-sub" role="alert">{error}</p>}
                {cost && (
                    <>
                        <div className="pt-cost-row">
                            <span><b>Storage</b><small>{items(cost.storage.photos)} · {formatBytes(cost.storage.billedBytes)}, for the whole month</small></span>
                            <span>{formatCost(cost.storage.cost, cost.currency)}</span>
                        </div>
                        <div className="pt-cost-row">
                            <span><b>Uploads</b><small>{items(cost.upload.photos)} · {formatBytes(cost.upload.bytes)} this month</small></span>
                            <span>{formatCost(cost.upload.cost, cost.currency)}</span>
                        </div>
                        <div className="pt-cost-row">
                            <span><b>Processing</b><small>Faces, places, text and search for this month’s uploads</small></span>
                            <span>{formatCost(cost.processing.cost, cost.currency)}</span>
                        </div>
                        <div className="pt-cost-row total">
                            <span><b>{monthName(cost.month)}</b></span>
                            <span>about {formatCost(cost.total, cost.currency)}</span>
                        </div>
                    </>
                )}
            </div>
            <p className="pt-page-sub">
                An upper-end estimate at Azure list prices, not a bill. Viewing and downloading photos, and the servers all
                libraries share, aren’t included.
            </p>
        </section>
    );
};

/** One-line figure for a library on the admin's All libraries page. */
export const PlatformLibraryCost: React.FC<{ libraryId: string }> = ({ libraryId }) => {
    const [text, setText] = useState('estimating cost…');
    useEffect(() => {
        let live = true;
        library.getPlatformLibraryCost(libraryId)
            .then((cost) => { if (live) setText(`about ${formatCost(cost.total, cost.currency)} this month`); })
            .catch(() => { if (live) setText('cost unavailable'); });
        return () => { live = false; };
    }, [libraryId]);
    return <>{text}</>;
};

/** Cost column on the All libraries list: the figure, with "this month" under it. */
export const PlatformCostCell: React.FC<{ libraryId: string }> = ({ libraryId }) => {
    const [text, setText] = useState('');
    useEffect(() => {
        let live = true;
        library.getPlatformLibraryCost(libraryId)
            .then((cost) => { if (live) setText(formatCost(cost.total, cost.currency)); })
            .catch(() => { if (live) setText('Unavailable'); });
        return () => { live = false; };
    }, [libraryId]);
    return <>{text || '…'}<small>this month</small></>;
};
