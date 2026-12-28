// @vitest-environment jsdom
import '@/test/dom'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { NeonAuthClient } from '@/lib/auth'
import { AuthScreen } from './AuthScreen'

function mockClient(overrides: Partial<{
  signInEmail: ReturnType<typeof vi.fn>
  signUpEmail: ReturnType<typeof vi.fn>
  verifyEmail: ReturnType<typeof vi.fn>
  sendVerificationOtp: ReturnType<typeof vi.fn>
  requestPasswordReset: ReturnType<typeof vi.fn>
  resetPassword: ReturnType<typeof vi.fn>
}> = {}) {
  const fns = {
    signInEmail: overrides.signInEmail ?? vi.fn(async () => ({ data: {}, error: null })),
    signUpEmail: overrides.signUpEmail ?? vi.fn(async () => ({ data: {}, error: null })),
    verifyEmail: overrides.verifyEmail ?? vi.fn(async () => ({ data: {}, error: null })),
    sendVerificationOtp: overrides.sendVerificationOtp ?? vi.fn(async () => ({ data: {}, error: null })),
    requestPasswordReset: overrides.requestPasswordReset ?? vi.fn(async () => ({ data: {}, error: null })),
    resetPassword: overrides.resetPassword ?? vi.fn(async () => ({ data: {}, error: null })),
  }
  const client = {
    signIn: { email: fns.signInEmail },
    signUp: { email: fns.signUpEmail },
    emailOtp: {
      verifyEmail: fns.verifyEmail,
      sendVerificationOtp: fns.sendVerificationOtp,
    },
    requestPasswordReset: fns.requestPasswordReset,
    resetPassword: fns.resetPassword,
  } as unknown as NeonAuthClient
  return { client, fns }
}

describe('AuthScreen', () => {
  it('signs in with email and password and shows non-enumerating error on failure', async () => {
    const user = userEvent.setup()
    const onAuthenticated = vi.fn()
    const { client, fns } = mockClient({
      signInEmail: vi.fn()
        .mockResolvedValueOnce({ data: null, error: { message: 'User not found' } })
        .mockResolvedValueOnce({ data: { user: { id: 'u1' } }, error: null }),
    })

    render(<AuthScreen mode="sign-in" client={client} onAuthenticated={onAuthenticated} />)

    await user.type(screen.getByLabelText('Email'), 'alice@example.com')
    await user.type(screen.getByLabelText('Password'), 'wrongpass123')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByText('Invalid email or password')).toBeTruthy()
    expect(screen.queryByText('User not found')).toBeNull()
    expect(onAuthenticated).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(onAuthenticated).toHaveBeenCalledOnce()
    expect(fns.signInEmail).toHaveBeenCalledWith({ email: 'alice@example.com', password: 'wrongpass123' })
  })

  it('signs up and advances to 6-digit verification code when required', async () => {
    const user = userEvent.setup()
    const onAuthenticated = vi.fn()
    const { client, fns } = mockClient()

    render(
      <AuthScreen
        mode="sign-in"
        client={client}
        requireEmailVerification
        onAuthenticated={onAuthenticated}
      />,
    )

    await user.click(screen.getByRole('button', { name: 'Create account' }))
    await user.type(screen.getByLabelText('Name'), 'Alice')
    await user.type(screen.getByLabelText('Email'), 'alice@example.com')
    await user.type(screen.getByLabelText('Password'), 'secret1234')
    await user.click(screen.getByRole('button', { name: 'Create account' }))

    expect(await screen.findByRole('heading', { name: 'Verify your email' })).toBeTruthy()
    expect(fns.signUpEmail).toHaveBeenCalledWith({
      name: 'Alice',
      email: 'alice@example.com',
      password: 'secret1234',
    })
    expect(onAuthenticated).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Resend code' }))
    expect(fns.sendVerificationOtp).toHaveBeenCalledWith({
      email: 'alice@example.com',
      type: 'email-verification',
    })

    await user.type(screen.getByLabelText('Verification code'), '654321')
    await user.click(screen.getByRole('button', { name: 'Verify email' }))

    expect(fns.verifyEmail).toHaveBeenCalledWith({ email: 'alice@example.com', otp: '654321' })
    expect(onAuthenticated).toHaveBeenCalledOnce()
  })

  it('handles forgot-password requests with origin redirectTo', async () => {
    const user = userEvent.setup()
    const { client, fns } = mockClient()

    render(<AuthScreen mode="sign-in" client={client} onAuthenticated={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Forgot password?' }))
    await user.type(screen.getByLabelText('Email'), 'alice@example.com')
    await user.click(screen.getByRole('button', { name: 'Send reset link' }))

    expect(fns.requestPasswordReset).toHaveBeenCalledWith({
      email: 'alice@example.com',
      redirectTo: `${window.location.origin}/`,
    })
    expect(await screen.findByRole('status')).toBeTruthy()
  })

  it('resets password with in-memory token and clears landing params', async () => {
    const user = userEvent.setup()
    const onClearLandingParams = vi.fn()
    const { client, fns } = mockClient()

    render(
      <AuthScreen
        mode="reset-password"
        client={client}
        resetToken="reset-tok-1"
        onClearLandingParams={onClearLandingParams}
        onAuthenticated={vi.fn()}
      />,
    )

    await user.type(screen.getByLabelText('New password'), 'newpass1234')
    await user.type(screen.getByLabelText('Confirm password'), 'newpass1234')
    await user.click(screen.getByRole('button', { name: 'Reset password' }))

    expect(fns.resetPassword).toHaveBeenCalledWith({
      newPassword: 'newpass1234',
      token: 'reset-tok-1',
    })
    expect(onClearLandingParams).toHaveBeenCalledOnce()
    expect(await screen.findByText('Password updated. Sign in with your new password.')).toBeTruthy()
  })

  it('shows invalid token error when authError=INVALID_TOKEN', async () => {
    const user = userEvent.setup()
    const onClearLandingParams = vi.fn()
    const { client } = mockClient()

    render(
      <AuthScreen
        mode="reset-password"
        client={client}
        authError="INVALID_TOKEN"
        onClearLandingParams={onClearLandingParams}
        onAuthenticated={vi.fn()}
      />,
    )

    expect(screen.getByText('This password reset link is invalid or has expired.')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Request a new link' }))
    expect(onClearLandingParams).toHaveBeenCalledOnce()
    expect(await screen.findByRole('heading', { name: 'Forgot password' })).toBeTruthy()
  })

  it('renders account-disabled screen with Sign out action', async () => {
    const user = userEvent.setup()
    const onSignOut = vi.fn()

    render(<AuthScreen mode="disabled" onSignOut={onSignOut} onAuthenticated={vi.fn()} />)
    expect(screen.getByText(/Your account is disabled/)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    expect(onSignOut).toHaveBeenCalledOnce()
  })

  it('handles legacy bearer-token sign-in and shows Invalid bearer token on 401', async () => {
    const user = userEvent.setup()
    const onBearerSubmit = vi.fn(async (token: string) =>
      token === 'good-token' ? null : 'Invalid bearer token',
    )

    render(<AuthScreen mode="bearer" onBearerSubmit={onBearerSubmit} onAuthenticated={vi.fn()} />)
    await user.type(screen.getByLabelText('API bearer token'), 'bad-token')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByText('Invalid bearer token')).toBeTruthy()

    await user.clear(screen.getByLabelText('API bearer token'))
    await user.type(screen.getByLabelText('API bearer token'), 'good-token')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(onBearerSubmit).toHaveBeenLastCalledWith('good-token')
  })
})
