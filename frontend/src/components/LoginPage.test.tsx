import React from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ login: vi.fn(), forgot: vi.fn(), hint: vi.fn(() => '') }));
vi.mock('../config/appConfig', () => ({ getRuntimeConfig: () => ({ authMode: 'password' }) }));
vi.mock('../services/apiClient', () => ({ setUserId: vi.fn() }));
vi.mock('../services/passwordAuthClient', () => ({
    SIGN_IN_FAILED_MESSAGE: "That email or password isn't right. Try again, or reset your password.",
    getEmailHint: mocks.hint,
    login: mocks.login,
    requestPasswordReset: mocks.forgot,
}));
import LoginPage from './LoginPage';

const mount = () => render(
    <MemoryRouter>
        <LoginPage authEnabled authReady displayName="" onSignIn={async () => {}} />
    </MemoryRouter>,
);
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
    mocks.login.mockReset();
    mocks.forgot.mockReset().mockResolvedValue(undefined);
    mocks.hint.mockReturnValue('');
});
afterEach(cleanup);

it('draws the mock-up sign-in: brand, labels above the fields, forgot beside the password', () => {
    mount();
    expect(screen.getByRole('heading', { name: 'Welcome back' })).toBeTruthy();
    expect(screen.getByText('Sign in to your photos and videos.')).toBeTruthy();
    expect(screen.getByLabelText('Email address')).toBeTruthy();
    expect(screen.getByLabelText('Password')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Forgot password?' })).toBeTruthy();
    expect(screen.queryByText('Back to gallery')).toBeNull();
    expect(screen.queryByText('ACCESS')).toBeNull();
    expect((screen.getByRole('button', { name: 'Sign in' }) as HTMLButtonElement).disabled).toBe(true);
});

it('shows what was typed when the eye is toggled', () => {
    mount();
    type('Password', 'hunter2hunter2');
    expect((screen.getByLabelText('Password') as HTMLInputElement).type).toBe('password');
    fireEvent.click(screen.getByRole('button', { name: 'Show password' }));
    expect((screen.getByLabelText('Password') as HTMLInputElement).type).toBe('text');
    fireEvent.click(screen.getByRole('button', { name: 'Hide password' }));
    expect((screen.getByLabelText('Password') as HTMLInputElement).type).toBe('password');
});

it('names the problem, marks both fields and keeps what was typed after a failed sign-in', async () => {
    mocks.login.mockRejectedValue(new Error("That email or password isn't right. Try again, or reset your password."));
    mount();
    type('Email address', 'rajat@example.com');
    type('Password', 'wrong-password');
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Sign in' })); });
    expect(screen.getByRole('alert').textContent).toContain("That email or password isn't right. Try again, or reset your password.");
    expect(screen.getByLabelText('Email address').getAttribute('aria-invalid')).toBe('true');
    expect(screen.getByLabelText('Password').getAttribute('aria-invalid')).toBe('true');
    expect((screen.getByLabelText('Email address') as HTMLInputElement).value).toBe('rajat@example.com');
    expect((screen.getByLabelText('Password') as HTMLInputElement).value).toBe('wrong-password');
});

it('asks for the email before sending a reset, marking only that field', async () => {
    mount();
    fireEvent.click(screen.getByRole('button', { name: 'Forgot password?' }));
    expect(mocks.forgot).not.toHaveBeenCalled();
    expect(screen.getByRole('alert').textContent).toContain('Enter your email address first');
    expect(screen.getByLabelText('Email address').getAttribute('aria-invalid')).toBe('true');
    expect(screen.getByLabelText('Password').getAttribute('aria-invalid')).toBeNull();
});

it('confirms a reset in the same words whatever the outcome, with a way back', async () => {
    mocks.forgot.mockRejectedValue(new Error('nope'));
    mount();
    type('Email address', 'rajat@example.com');
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Forgot password?' })).valueOf(); });
    expect(screen.getByRole('heading', { name: 'Check your email' })).toBeTruthy();
    expect(screen.getByText(/If rajat@example.com has an account, we've sent a link/)).toBeTruthy();
    expect(screen.getByText(/It works for one hour/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Back to sign in' }));
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeTruthy();
    expect((screen.getByLabelText('Email address') as HTMLInputElement).value).toBe('rajat@example.com');
});

it('shows "Sending link…" on the forgot button while the reset request runs', async () => {
    let finish: () => void = () => {};
    mocks.forgot.mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
    mount();
    type('Email address', 'busy@example.com');
    fireEvent.click(screen.getByRole('button', { name: 'Forgot password?' }));
    const busy = screen.getByRole('button', { name: 'Sending email…' }) as HTMLButtonElement;
    expect(busy.disabled).toBe(true);
    await act(async () => { finish(); });
    expect(screen.getByRole('heading', { name: 'Check your email' })).toBeTruthy();
});

it('shows a busy label and a result when the reset link is sent again', async () => {
    vi.useFakeTimers();
    mount();
    type('Email address', 'again@example.com');
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Forgot password?' })); });
    await act(async () => { vi.advanceTimersByTime(10_500); });
    let finish: () => void = () => {};
    mocks.forgot.mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
    fireEvent.click(screen.getByRole('button', { name: 'send it again' }));
    expect((screen.getByRole('button', { name: 'sending email…' }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { finish(); });
    expect(screen.getByRole('status').textContent).toContain('We sent it again.');
    vi.useRealTimers();
});

it('disables the resend button for 10 seconds with a live countdown', async () => {
    vi.useFakeTimers();
    mount();
    type('Email address', 'cool@example.com');
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Forgot password?' })); });
    const countdown = () => screen.getByRole('button', { name: /^resend in \d+s$/ }) as HTMLButtonElement;
    expect(countdown().disabled).toBe(true);
    expect(countdown().textContent).toBe('resend in 10s');
    await act(async () => { vi.advanceTimersByTime(3_000); });
    expect(countdown().textContent).toBe('resend in 7s');
    fireEvent.click(countdown());
    expect(mocks.forgot).toHaveBeenCalledTimes(1);
    await act(async () => { vi.advanceTimersByTime(7_500); });
    const ready = screen.getByRole('button', { name: 'send it again' }) as HTMLButtonElement;
    expect(ready.disabled).toBe(false);
    await act(async () => { fireEvent.click(ready); });
    expect(mocks.forgot).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('button', { name: /^resend in \d+s$/ })).toBeTruthy();
    vi.useRealTimers();
});
