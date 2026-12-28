import { useId, useState, type FormEvent, type ReactNode } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Field, FieldDescription, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import type { NeonAuthClient } from '@/lib/auth'

export type AuthScreenMode =
  | 'sign-in'
  | 'sign-up'
  | 'verify-email'
  | 'forgot-password'
  | 'reset-password'
  | 'disabled'
  | 'bearer'

export interface AuthScreenProps {
  mode: AuthScreenMode
  client?: NeonAuthClient
  requireEmailVerification?: boolean
  resetToken?: string | null
  authError?: string | null
  initialError?: string
  onAuthenticated: () => void
  onBearerSubmit?: (token: string) => Promise<string | null>
  onSignOut?: () => Promise<void> | void
  onClearLandingParams?: () => void
  onModeChange?: (mode: AuthScreenMode) => void
}

function AuthCard({ title, description, children }: {
  title: string
  description: string
  children: ReactNode
}) {
  return (
    <main className="flex min-h-dvh items-center justify-center bg-background p-4 sm:p-6">
      <section className="w-full max-w-sm rounded-xl border bg-card p-6 text-card-foreground shadow-sm">
        <header className="mb-5 grid gap-1">
          <p className="text-xs font-medium text-muted-foreground">Qredence Fleet</p>
          <h1 className="text-lg font-semibold tracking-tight">{title}</h1>
          <p className="text-sm text-muted-foreground">{description}</p>
        </header>
        {children}
      </section>
    </main>
  )
}

function StatusMessages({ error, notice }: { error: string; notice: string }) {
  return (
    <>
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {!error && notice && (
        <p role="status" className="text-sm text-muted-foreground">{notice}</p>
      )}
    </>
  )
}

function resultErrorMessage(result: unknown, fallback: string): string {
  if (result && typeof result === 'object' && 'error' in result) {
    const err = (result as { error?: { message?: unknown } | null }).error
    if (err && typeof err.message === 'string' && err.message.trim()) return err.message
  }
  return fallback
}

function SignInForm({ client, notice, onAuthenticated, onSwitch }: {
  client?: NeonAuthClient
  notice: string
  onAuthenticated: () => void
  onSwitch: (mode: AuthScreenMode) => void
}) {
  const emailId = useId()
  const passwordId = useId()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    if (!client || pending) return
    setPending(true)
    setError('')
    try {
      const result = await client.signIn.email({ email: email.trim(), password })
      if (result.error) {
        setError('Invalid email or password')
        return
      }
      onAuthenticated()
    } catch {
      setError('Invalid email or password')
    } finally {
      setPending(false)
    }
  }

  return (
    <form onSubmit={(event) => void handleSubmit(event)} className="grid gap-4">
      <FieldGroup>
        <Field>
          <FieldLabel htmlFor={emailId}>Email</FieldLabel>
          <Input
            id={emailId}
            type="email"
            autoComplete="email"
            required
            disabled={pending}
            value={email}
            onChange={(event) => setEmail(event.target.value)}
          />
        </Field>
        <Field>
          <FieldLabel htmlFor={passwordId}>Password</FieldLabel>
          <Input
            id={passwordId}
            type="password"
            autoComplete="current-password"
            required
            disabled={pending}
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </Field>
      </FieldGroup>
      <StatusMessages error={error} notice={notice} />
      <Button type="submit" disabled={pending}>
        {pending ? 'Signing in…' : 'Sign in'}
      </Button>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <Button type="button" variant="link" size="xs" onClick={() => onSwitch('forgot-password')}>
          Forgot password?
        </Button>
        <Button type="button" variant="link" size="xs" onClick={() => onSwitch('sign-up')}>
          Create account
        </Button>
      </div>
    </form>
  )
}

function SignUpForm({ client, requireEmailVerification, onAuthenticated, onVerify, onSwitch }: {
  client?: NeonAuthClient
  requireEmailVerification: boolean
  onAuthenticated: () => void
  onVerify: (email: string) => void
  onSwitch: (mode: AuthScreenMode) => void
}) {
  const nameId = useId()
  const emailId = useId()
  const passwordId = useId()
  const [name, setName] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    if (!client || pending) return
    setPending(true)
    setError('')
    const trimmedEmail = email.trim()
    try {
      const result = await client.signUp.email({
        name: name.trim(),
        email: trimmedEmail,
        password,
      })
      if (result.error) {
        setError(resultErrorMessage(result, 'Could not create account.'))
        return
      }
      if (requireEmailVerification) {
        onVerify(trimmedEmail)
        return
      }
      onAuthenticated()
    } catch {
      setError('Could not create account.')
    } finally {
      setPending(false)
    }
  }

  return (
    <form onSubmit={(event) => void handleSubmit(event)} className="grid gap-4">
      <FieldGroup>
        <Field>
          <FieldLabel htmlFor={nameId}>Name</FieldLabel>
          <Input
            id={nameId}
            type="text"
            autoComplete="name"
            required
            disabled={pending}
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
        </Field>
        <Field>
          <FieldLabel htmlFor={emailId}>Email</FieldLabel>
          <Input
            id={emailId}
            type="email"
            autoComplete="email"
            required
            disabled={pending}
            value={email}
            onChange={(event) => setEmail(event.target.value)}
          />
        </Field>
        <Field>
          <FieldLabel htmlFor={passwordId}>Password</FieldLabel>
          <Input
            id={passwordId}
            type="password"
            autoComplete="new-password"
            minLength={8}
            required
            disabled={pending}
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </Field>
      </FieldGroup>
      <StatusMessages error={error} notice="" />
      <Button type="submit" disabled={pending}>
        {pending ? 'Creating account…' : 'Create account'}
      </Button>
      <div className="flex justify-center">
        <Button type="button" variant="link" size="xs" onClick={() => onSwitch('sign-in')}>
          Already have an account? Sign in
        </Button>
      </div>
    </form>
  )
}

function VerifyEmailForm({ client, email, onAuthenticated, onSwitch }: {
  client?: NeonAuthClient
  email: string
  onAuthenticated: () => void
  onSwitch: (mode: AuthScreenMode) => void
}) {
  const codeId = useId()
  const [otp, setOtp] = useState('')
  const [pending, setPending] = useState(false)
  const [resending, setResending] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState(`Enter the 6-digit code sent to ${email || 'your email'}.`)

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    if (!client || pending) return
    setPending(true)
    setError('')
    try {
      const result = await client.emailOtp.verifyEmail({ email, otp: otp.trim() })
      if (result.error) {
        setError(resultErrorMessage(result, 'Invalid verification code.'))
        return
      }
      onAuthenticated()
    } catch {
      setError('Invalid verification code.')
    } finally {
      setPending(false)
    }
  }

  async function handleResend() {
    if (!client || !email || resending) return
    setResending(true)
    setError('')
    try {
      const result = await client.emailOtp.sendVerificationOtp({
        email,
        type: 'email-verification',
      })
      if (result.error) {
        setError(resultErrorMessage(result, 'Could not resend code.'))
        return
      }
      setNotice(`A new verification code was sent to ${email}.`)
    } catch {
      setError('Could not resend code.')
    } finally {
      setResending(false)
    }
  }

  return (
    <form onSubmit={(event) => void handleSubmit(event)} className="grid gap-4">
      <FieldGroup>
        <Field>
          <FieldLabel htmlFor={codeId}>Verification code</FieldLabel>
          <Input
            id={codeId}
            type="text"
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={6}
            pattern="[0-9]{6}"
            placeholder="123456"
            required
            disabled={pending}
            value={otp}
            onChange={(event) => setOtp(event.target.value.replace(/\D/g, '').slice(0, 6))}
          />
          <FieldDescription>Enter the 6-digit code from your email.</FieldDescription>
        </Field>
      </FieldGroup>
      <StatusMessages error={error} notice={notice} />
      <Button type="submit" disabled={pending || otp.length !== 6}>
        {pending ? 'Verifying…' : 'Verify email'}
      </Button>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <Button type="button" variant="link" size="xs" disabled={resending} onClick={() => void handleResend()}>
          {resending ? 'Sending…' : 'Resend code'}
        </Button>
        <Button type="button" variant="link" size="xs" onClick={() => onSwitch('sign-in')}>
          Back to sign in
        </Button>
      </div>
    </form>
  )
}

function ForgotPasswordForm({ client, onSwitch }: {
  client?: NeonAuthClient
  onSwitch: (mode: AuthScreenMode) => void
}) {
  const emailId = useId()
  const [email, setEmail] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    if (!client || pending) return
    setPending(true)
    setError('')
    setNotice('')
    try {
      const result = await client.requestPasswordReset({
        email: email.trim(),
        redirectTo: `${window.location.origin}/`,
      })
      if (result.error) {
        setError(resultErrorMessage(result, 'Could not request password reset.'))
        return
      }
      setNotice('If an account exists for that email, a password reset link has been sent.')
    } catch {
      setError('Could not request password reset.')
    } finally {
      setPending(false)
    }
  }

  return (
    <form onSubmit={(event) => void handleSubmit(event)} className="grid gap-4">
      <FieldGroup>
        <Field>
          <FieldLabel htmlFor={emailId}>Email</FieldLabel>
          <Input
            id={emailId}
            type="email"
            autoComplete="email"
            required
            disabled={pending}
            value={email}
            onChange={(event) => setEmail(event.target.value)}
          />
        </Field>
      </FieldGroup>
      <StatusMessages error={error} notice={notice} />
      <Button type="submit" disabled={pending}>
        {pending ? 'Sending link…' : 'Send reset link'}
      </Button>
      <div className="flex justify-center">
        <Button type="button" variant="link" size="xs" onClick={() => onSwitch('sign-in')}>
          Back to sign in
        </Button>
      </div>
    </form>
  )
}

function ResetPasswordForm({ client, resetToken, authError, onComplete, onRequestNew }: {
  client?: NeonAuthClient
  resetToken?: string | null
  authError?: string | null
  onComplete: () => void
  onRequestNew: () => void
}) {
  const passwordId = useId()
  const confirmId = useId()
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')

  if (authError || !resetToken) {
    const message = authError === 'INVALID_TOKEN'
      ? 'This password reset link is invalid or has expired.'
      : authError || 'This password reset link is invalid or missing.'
    return (
      <div className="grid gap-4">
        <Alert variant="destructive">
          <AlertDescription>{message}</AlertDescription>
        </Alert>
        <Button type="button" onClick={onRequestNew}>Request a new link</Button>
      </div>
    )
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    if (!client || !resetToken || pending) return
    if (password !== confirm) {
      setError('Passwords do not match.')
      return
    }
    setPending(true)
    setError('')
    try {
      const result = await client.resetPassword({ newPassword: password, token: resetToken })
      if (result.error) {
        setError(resultErrorMessage(result, 'Could not reset password.'))
        return
      }
      onComplete()
    } catch {
      setError('Could not reset password.')
    } finally {
      setPending(false)
    }
  }

  return (
    <form onSubmit={(event) => void handleSubmit(event)} className="grid gap-4">
      <FieldGroup>
        <Field>
          <FieldLabel htmlFor={passwordId}>New password</FieldLabel>
          <Input
            id={passwordId}
            type="password"
            autoComplete="new-password"
            minLength={8}
            required
            disabled={pending}
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </Field>
        <Field>
          <FieldLabel htmlFor={confirmId}>Confirm password</FieldLabel>
          <Input
            id={confirmId}
            type="password"
            autoComplete="new-password"
            minLength={8}
            required
            disabled={pending}
            value={confirm}
            onChange={(event) => setConfirm(event.target.value)}
          />
        </Field>
      </FieldGroup>
      <StatusMessages error={error} notice="" />
      <Button type="submit" disabled={pending}>
        {pending ? 'Updating password…' : 'Reset password'}
      </Button>
    </form>
  )
}

function BearerForm({ initialError = '', onBearerSubmit }: {
  initialError?: string
  onBearerSubmit?: (token: string) => Promise<string | null>
}) {
  const tokenId = useId()
  const [token, setToken] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState(initialError)

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    if (!onBearerSubmit || pending) return
    const cleaned = token.trim()
    if (!cleaned) {
      setError('Enter a bearer token.')
      return
    }
    setPending(true)
    setError('')
    try {
      const failure = await onBearerSubmit(cleaned)
      if (failure) setError(failure)
    } finally {
      setPending(false)
    }
  }

  return (
    <form onSubmit={(event) => void handleSubmit(event)} className="grid gap-4">
      <FieldGroup>
        <Field>
          <FieldLabel htmlFor={tokenId}>API bearer token</FieldLabel>
          <Input
            id={tokenId}
            type="password"
            autoComplete="off"
            required
            disabled={pending}
            value={token}
            onChange={(event) => setToken(event.target.value)}
          />
          <FieldDescription>Stored in this browser tab’s session storage only.</FieldDescription>
        </Field>
      </FieldGroup>
      <StatusMessages error={error} notice="" />
      <Button type="submit" disabled={pending}>
        {pending ? 'Signing in…' : 'Sign in'}
      </Button>
    </form>
  )
}

function DisabledView({ onSignOut }: { onSignOut?: () => Promise<void> | void }) {
  return (
    <div className="grid gap-4">
      <Alert variant="destructive">
        <AlertDescription>Your account is disabled. Contact your administrator for access.</AlertDescription>
      </Alert>
      <Button type="button" variant="outline" onClick={() => void onSignOut?.()}>
        Sign out
      </Button>
    </div>
  )
}

const modeMeta: Record<AuthScreenMode, { title: string; description: string }> = {
  'sign-in': { title: 'Sign in', description: 'Sign in to access your Fleet workspace.' },
  'sign-up': { title: 'Create account', description: 'Create an account to start a private workspace.' },
  'verify-email': { title: 'Verify your email', description: 'Confirm your email address to continue.' },
  'forgot-password': { title: 'Forgot password', description: 'We will email you a link to reset your password.' },
  'reset-password': { title: 'Reset password', description: 'Choose a new password for your account.' },
  disabled: { title: 'Account disabled', description: 'Access to this workspace is currently blocked.' },
  bearer: { title: 'Workspace access', description: 'Enter the API bearer token to continue.' },
}

export function AuthScreen({
  mode: initialMode,
  client,
  requireEmailVerification = false,
  resetToken = null,
  authError = null,
  initialError = '',
  onAuthenticated,
  onBearerSubmit,
  onSignOut,
  onClearLandingParams,
  onModeChange,
}: AuthScreenProps) {
  const [mode, setMode] = useState<AuthScreenMode>(initialMode)
  const [verifyEmail, setVerifyEmail] = useState('')
  const [notice, setNotice] = useState('')
  const meta = modeMeta[mode]

  function switchMode(next: AuthScreenMode, nextNotice = '') {
    setNotice(nextNotice)
    setMode(next)
    onModeChange?.(next)
  }

  return (
    <AuthCard title={meta.title} description={meta.description}>
      {mode === 'sign-in' && (
        <SignInForm client={client} notice={notice} onAuthenticated={onAuthenticated} onSwitch={(next) => switchMode(next)} />
      )}
      {mode === 'sign-up' && (
        <SignUpForm
          client={client}
          requireEmailVerification={requireEmailVerification}
          onAuthenticated={onAuthenticated}
          onVerify={(email) => {
            setVerifyEmail(email)
            switchMode('verify-email')
          }}
          onSwitch={(next) => switchMode(next)}
        />
      )}
      {mode === 'verify-email' && (
        <VerifyEmailForm
          client={client}
          email={verifyEmail}
          onAuthenticated={onAuthenticated}
          onSwitch={(next) => switchMode(next)}
        />
      )}
      {mode === 'forgot-password' && (
        <ForgotPasswordForm client={client} onSwitch={(next) => switchMode(next)} />
      )}
      {mode === 'reset-password' && (
        <ResetPasswordForm
          client={client}
          resetToken={resetToken}
          authError={authError}
          onComplete={() => {
            onClearLandingParams?.()
            switchMode('sign-in', 'Password updated. Sign in with your new password.')
          }}
          onRequestNew={() => {
            onClearLandingParams?.()
            switchMode('forgot-password')
          }}
        />
      )}
      {mode === 'disabled' && <DisabledView onSignOut={onSignOut} />}
      {mode === 'bearer' && <BearerForm initialError={initialError} onBearerSubmit={onBearerSubmit} />}
    </AuthCard>
  )
}
