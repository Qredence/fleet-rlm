import { useRef, useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter,
  AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { errorMessage } from '@/lib/api'

export interface Removal {
  title: string
  description: string
  run: () => Promise<void>
}

export function RemoveKnowledgeDialog({ removal, onClose, finalFocus }: {
  removal: Removal | null
  onClose: () => void
  finalFocus: () => HTMLElement | null
}) {
  const cancel = useRef<HTMLButtonElement>(null)
  const [working, setWorking] = useState(false)
  const [error, setError] = useState('')
  async function remove() {
    if (!removal) return
    setWorking(true)
    setError('')
    try {
      await removal.run()
      onClose()
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setWorking(false)
    }
  }
  return (
    <AlertDialog open={Boolean(removal)} onOpenChange={(open) => {
      if (open || working) return
      setError('')
      onClose()
    }}>
      <AlertDialogContent initialFocus={cancel} finalFocus={finalFocus}>
        <AlertDialogHeader>
          <AlertDialogTitle>{removal?.title}</AlertDialogTitle>
          <AlertDialogDescription>{removal?.description}</AlertDialogDescription>
        </AlertDialogHeader>
        {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
        <AlertDialogFooter>
          <AlertDialogCancel ref={cancel} disabled={working}>Cancel</AlertDialogCancel>
          <Button variant="destructive" disabled={working} onClick={() => void remove()}>Remove</Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
