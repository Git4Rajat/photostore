// Single-owner password authentication client (AUTH_MODE=password).
//
// Talks to the backend /auth/* endpoints and stores the signed session token
// in localStorage under the SAME key the HTTP clients already attach as a
// Bearer token (`photostore.passwordAuthToken`), so authenticated API calls
// work without any further wiring.

import { watchedFetch } from './backendWaking';
import { getRuntimeConfig } from '../config/appConfig';
import { clearLibraryClientData } from './clientDataReset';

const TOKEN_KEY = 'photostore.passwordAuthToken';
// A non-sensitive hint (the owner's email) kept across logout so the login form
// can always show and pre-fill the email field instead of relying on the
// browser's password-manager autofill, which only appears once a credential is
// saved and disappears when the cache is cleared.
const EMAIL_HINT_KEY = 'photostore.ownerEmail';

export const getEmailHint = (): string => {
    try {
        return window.localStorage.getItem(EMAIL_HINT_KEY) || '';
    } catch {
        return '';
    }
};

const setEmailHint = (email: string): void => {
    try {
        if (email) {
            window.localStorage.setItem(EMAIL_HINT_KEY, email);
        }
    } catch {
        // ignore storage failures
    }
};

const apiBase = (): string => (getRuntimeConfig().apiBaseUrl || '').replace(/\/$/, '');

const url = (path: string): string => `${apiBase()}${path}`;

export const getToken = (): string | null => {
    try {
        return window.localStorage.getItem(TOKEN_KEY);
    } catch {
        return null;
    }
};

// The `lib` claim of an arbitrary token (not necessarily the stored one), used
// to detect an account/library switch when a new token is issued.
const libOf = (token: string): string => String(decodePayload(token)?.lib || '');

const setToken = (token: string): void => {
    try {
        // A new token for a DIFFERENT library means the user switched accounts
        // (login as another email, library switch, invite accept, Entra
        // re-exchange). Drop the previous library's cached photos/indexes first
        // so the gallery can't replay the old account's data under the new
        // session. A later reload (triggered by the switch flows) then boots
        // into the new account with a clean in-memory store too.
        const previous = getToken();
        if (previous && libOf(previous) && libOf(previous) !== libOf(token)) {
            clearLibraryClientData();
        }
        window.localStorage.setItem(TOKEN_KEY, token);
    } catch {
        // ignore storage failures
    }
};

// Shared session-token setter used by the library endpoints (switch/leave/
// accept/change-password) and the Entra token exchange, all of which re-issue
// the Photostore session token that every API call attaches as its Bearer.
export const setSessionToken = (token: string): void => setToken(token);

export const clearToken = (): void => {
    try {
        window.localStorage.removeItem(TOKEN_KEY);
    } catch {
        // ignore
    }
};

// Decode a JWT payload without verifying (verification is the server's job).
// JWT segments are base64url ('-'/'_', no padding), which atob() cannot decode
// directly, so normalize to standard base64 first.
const decodePayload = (token: string): Record<string, unknown> | null => {
    try {
        const segment = token.split('.')[1] || '';
        const base64 = segment.replace(/-/g, '+').replace(/_/g, '/')
            .padEnd(segment.length + ((4 - (segment.length % 4)) % 4), '=');
        return JSON.parse(atob(base64));
    } catch {
        return null;
    }
};

// Used only to check local expiry so we don't present an obviously-dead token.
const decodeExp = (token: string): number => {
    return Number(decodePayload(token)?.exp || 0);
};

export const hasValidSession = (): boolean => {
    const token = getToken();
    if (!token) {
        return false;
    }
    const exp = decodeExp(token);
    return exp > 0 && exp * 1000 > Date.now();
};

export const getEmailFromToken = (): string => {
    const token = getToken();
    if (!token) {
        return '';
    }
    return String(decodePayload(token)?.email || '');
};

// The account id (`sub` claim) the current session token belongs to. Used to
// detect when a cached token no longer matches the signed-in account.
export const getSubjectFromToken = (): string => {
    const token = getToken();
    if (!token) {
        return '';
    }
    return String(decodePayload(token)?.sub || '');
};

// The active library id (`lib` claim). Used to scope client-side caches so
// switching libraries doesn't replay the previous library's cached photos.
export const getActiveLibraryFromToken = (): string => {
    const token = getToken();
    if (!token) {
        return '';
    }
    return String(decodePayload(token)?.lib || '');
};

const parseError = async (response: Response, fallback: string): Promise<string> => {
    try {
        const body = await response.json();
        return body?.error || fallback;
    } catch {
        return fallback;
    }
};

// One sentence for a failed sign-in, whichever half was wrong: the sign-in page shows it as is.
export const SIGN_IN_FAILED_MESSAGE = "That email or password isn't right. Try again, or reset your password.";

export const login = async (email: string, password: string): Promise<void> => {
    const response = await watchedFetch(url('/auth/login'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, password }),
    });
    if (response.status === 401) {
        throw new Error(SIGN_IN_FAILED_MESSAGE);
    }
    if (!response.ok) {
        throw new Error(await parseError(response, SIGN_IN_FAILED_MESSAGE));
    }
    const body = await response.json();
    if (!body?.token) {
        throw new Error('Login did not return a session token.');
    }
    setToken(body.token);
    // Remember the authoritative owner email the backend resolved (falling back
    // to what the user typed) so the field stays pre-filled on the next visit.
    setEmailHint(String(body.email || email || ''));
};

export const logout = (): void => {
    // Revoke the session server-side too, so a copied token stops working. Best
    // effort: signing out locally must never wait on or fail because of the network.
    const token = getToken();
    if (token) {
        try {
            void fetch(url('/auth/logout'), {
                method: 'POST',
                headers: { Authorization: `Bearer ${token}` },
                keepalive: true,
            }).catch(() => undefined);
        } catch {
            // ignore: fall through to the local sign-out
        }
    }
    clearToken();
    // Drop the previous account's cached library data so the next sign-in
    // starts clean, and forget the email hint -- keeping it pre-filled the
    // last account's address, which is how a logout could silently re-submit
    // the wrong account on the next login (see clientDataReset.ts).
    clearLibraryClientData();
    try {
        window.localStorage.removeItem(EMAIL_HINT_KEY);
    } catch {
        // ignore storage failures
    }
};

export const requestPasswordReset = async (email = ''): Promise<void> => {
    // The backend is single-owner and always responds 200 to avoid leaking
    // configuration/state; the email is sent for parity but the server resolves
    // the owner address itself.
    await watchedFetch(url('/auth/forgot'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(email ? { email } : {}),
    });
};

export const resetPassword = async (token: string, newPassword: string): Promise<void> => {
    const response = await watchedFetch(url('/auth/reset'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token, newPassword }),
    });
    if (!response.ok) {
        throw new Error(await parseError(response, 'This reset link is invalid or has expired.'));
    }
};

