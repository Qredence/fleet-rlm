import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import type { AccountView } from '@/lib/api'
import type { SettingsTab } from './SettingsDialogBody'

const names = {
  provider: 'a model provider',
  primary_model: 'a primary model',
  daytona_key: 'a Daytona key',
}
const sentence = new Intl.ListFormat('en', { type: 'conjunction' })

function nextStep({ can_store_keys, missing, sandbox_image }: AccountView): { text: string; tab?: SettingsTab; action?: string } {
  const absent = missing.flatMap((item) => item === 'sandbox_image' ? [] : [names[item]])
  if (absent.length && !can_store_keys) {
    return { text: 'This server can’t store your keys yet. Ask your administrator to set FLEET_CREDENTIALS_ENCRYPTION_KEY.' }
  }
  if (absent.length) {
    const tab = missing[0] === 'provider' ? 'providers' : missing[0] === 'primary_model' ? 'models' : 'sandbox'
    return { text: `Before Fleet can answer, add ${sentence.format(absent)}.`, tab, action: 'Open Settings' }
  }
  switch (sandbox_image?.status) {
    case 'building':
      return { text: 'Daytona is building your sandbox image. This takes several minutes.' }
    case 'failed':
      return { text: 'Your sandbox image is not ready.', tab: 'sandbox', action: 'See why' }
    default:
      return { text: 'Fleet needs a new sandbox image in your Daytona account.', tab: 'sandbox', action: 'Open Settings' }
  }
}

/** Says what a user still has to set up before a message can be sent. */
export function AccountNotice({ account, onOpenSettings }: {
  account: AccountView
  onOpenSettings: (tab: SettingsTab) => void
}) {
  const { text, tab, action } = nextStep(account)
  return (
    <Alert role="status" className="flex flex-wrap items-center justify-between gap-2">
      <AlertDescription>{text}</AlertDescription>
      {tab && <Button type="button" size="sm" variant="outline" onClick={() => onOpenSettings(tab)}>{action}</Button>}
    </Alert>
  )
}
