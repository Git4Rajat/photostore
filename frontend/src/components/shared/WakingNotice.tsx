import React, { useEffect, useState } from 'react';
import { Check as CheckIcon, WifiOff as WifiOffIcon } from 'lucide-react';
import { COUNTDOWN_SECONDS, retryBackendWaking, type WakingPhase } from '../../services/backendWaking';
import { useBackendWaking, useClaimWakingSurface, useCurrentWakingSurface } from './useBackendWaking';
import { LogoLockup } from './Logo';
import './WakingNotice.css';

// Shown while a sleeping backend app starts (about 30 s from zero). Three shapes of one notice:
// full screen when there is nothing else to show, a floating card over the app or the saved gallery,
// and the same card inside the sign-in column.

type Shown = Exclude<WakingPhase, 'idle'>;
type Kind = 'full' | 'app' | 'gallery' | 'auth';

const WAKING = 'Waking up Keepsake';
const SLOW = 'Taking a little longer';
const DOWN = 'Keepsake isn’t waking up';

const COPY: Record<Shown, Record<Kind, [string, string]>> = {
    counting: {
        full: [WAKING, 'It naps when nobody is using it. This usually takes about 30 seconds.'],
        app: [WAKING, 'It was asleep. Keep this page open.'],
        gallery: [WAKING, 'Showing photos saved on this device'],
        auth: [WAKING, 'You can fill in your details meanwhile'],
    },
    overtime: {
        full: ['Taking a little longer than usual', 'Still trying. Keep this page open.'],
        app: [SLOW, 'Still trying. Keep this page open.'],
        gallery: [SLOW, 'Still trying. Your saved photos stay here.'],
        auth: [SLOW, 'Still trying. Keep this page open.'],
    },
    ready: {
        full: ['Keepsake is ready', 'Opening your library…'],
        app: ['Keepsake is ready', 'Carrying on…'],
        gallery: ['Keepsake is ready', 'Updating your library…'],
        auth: ['Keepsake is ready', 'You can sign in now'],
    },
    failed: {
        full: [DOWN, 'Check your connection, or try again in a minute.'],
        app: [DOWN, 'Try again in a minute'],
        gallery: [DOWN, 'Saved photos are still here'],
        auth: [DOWN, 'Try again in a minute'],
    },
    offline: {
        full: ['You’re offline', 'We’ll wake Keepsake as soon as you’re back.'],
        app: ['You’re offline', 'We’ll carry on when you’re back'],
        gallery: ['You’re offline', 'Showing photos saved on this device'],
        auth: ['You’re offline', 'Signing in needs a connection'],
    },
};

const secondsLeft = (startedAt: number) =>
    Math.min(COUNTDOWN_SECONDS, Math.max(1, Math.ceil(COUNTDOWN_SECONDS - (Date.now() - startedAt) / 1000)));

const useSecondsLeft = (startedAt: number, running: boolean): number => {
    const [, tick] = useState(0);
    useEffect(() => {
        if (!running) return undefined;
        const id = window.setInterval(() => tick((n) => n + 1), 250);
        return () => window.clearInterval(id);
    }, [running]);
    return secondsLeft(startedAt);
};

// The ring and its digits are hidden from screen readers: the status region speaks once per phase.
const Ring: React.FC<{ phase: Shown; startedAt: number }> = ({ phase, startedAt }) => {
    const left = useSecondsLeft(startedAt, phase === 'counting');
    const style = { '--left': phase === 'counting' ? left / COUNTDOWN_SECONDS : 1 } as React.CSSProperties;
    return (
        <span className={`wk-ring ${phase}`} style={style} aria-hidden="true">
            <svg className="wk-arc" viewBox="0 0 100 100">
                <circle className="wk-track" cx="50" cy="50" r="45" />
                <circle className="wk-value" cx="50" cy="50" r="45" />
            </svg>
            {phase === 'counting' && <span className="wk-num">{left}</span>}
            {phase === 'ready' && <CheckIcon className="wk-ico" />}
            {phase === 'failed' && <span className="wk-num wk-bang">!</span>}
            {phase === 'offline' && <WifiOffIcon className="wk-ico" />}
        </span>
    );
};

const Retry: React.FC<{ label: string }> = ({ label }) => (
    <button type="button" className="wk-btn" onClick={retryBackendWaking}>{label}</button>
);

export const WakingCard: React.FC<{ kind: Exclude<Kind, 'full'> }> = ({ kind }) => {
    const { phase, startedAt } = useBackendWaking();
    if (phase === 'idle') return null;
    const [title, sub] = COPY[phase][kind];
    return (
        <div className={`wk-card ${phase}${kind === 'auth' ? '' : ' wk-float'}`}>
            <Ring phase={phase} startedAt={startedAt} />
            <div className="wk-text">
                <b>{title}</b>
                <span>{sub}</span>
            </div>
            {phase === 'failed' && <Retry label="Retry" />}
        </div>
    );
};

/** Stands in for a loading screen: `fallback` until the server turns out to be asleep. */
export const WakingFullScreen: React.FC<{ fallback: React.ReactNode }> = ({ fallback }) => {
    useClaimWakingSurface('full');
    const { phase, startedAt } = useBackendWaking();
    if (phase === 'idle') return <>{fallback}</>;
    const [title, sub] = COPY[phase].full;
    return (
        <div className={`wk-full${phase === 'ready' ? ' wk-leaving' : ''}`}>
            <Ring phase={phase} startedAt={startedAt} />
            <p className="wk-title">{title}</p>
            <p className="wk-sub">{sub}</p>
            {phase === 'failed' && <Retry label="Try again" />}
            <LogoLockup size={22} className="wk-brand" />
        </div>
    );
};

/** Mounted once, beside the app: the floating card and the one spoken status. */
const WakingNotice: React.FC = () => {
    const { phase } = useBackendWaking();
    const surface = useCurrentWakingSurface();
    const spoken = phase === 'idle' ? '' : phase === 'counting' ? `${WAKING}. About 30 seconds.` : COPY[phase].full[0];
    return (
        <>
            <div className="wk-sr" role="status">{spoken}</div>
            {(surface === 'app' || surface === 'gallery') && <WakingCard kind={surface} />}
        </>
    );
};

export default WakingNotice;
