import { Plus, Terminal } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { Button } from '@/components/ui/button'
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@/components/ui/empty'
import { Skeleton } from '@/components/ui/skeleton'

export function ChatPlaceholder({
  title = 'Workspace',
  showHeader = true,
  loading,
  error,
  emptyTitle = 'Create your first project',
  emptyDescription = 'Create a project to organize files, memories, Skills and threads.',
  actionLabel,
  onAction,
  disabled,
}: {
  title?: string
  showHeader?: boolean
  loading?: boolean
  error?: string
  emptyTitle?: string
  emptyDescription?: string
  actionLabel: string
  onAction: (trigger?: HTMLElement | null) => void
  disabled?: boolean
}) {
  return (
    <>
      {showHeader && <PageHeader title={title} />}
      <div className="chat-content-rail flex flex-1 flex-col py-5 sm:py-7">
        {loading ? (
          <div role="status" aria-label="Loading conversation" className="flex flex-1 flex-col gap-4">
            <Skeleton className="ml-auto h-9 w-2/5 motion-reduce:animate-none" />
            <Skeleton className="h-20 w-4/5 motion-reduce:animate-none" />
            {showHeader && <Skeleton className="mt-auto h-28 w-full motion-reduce:animate-none" />}
          </div>
        ) : (
          <Empty className="flex-1">
            <EmptyHeader>
              <EmptyMedia variant="icon"><Terminal /></EmptyMedia>
              <EmptyTitle>{error ? 'Workspace unavailable' : emptyTitle}</EmptyTitle>
              <EmptyDescription>{error || emptyDescription}</EmptyDescription>
            </EmptyHeader>
            <EmptyContent>
              <Button disabled={disabled} onClick={(event) => onAction(event.currentTarget)}>
                {!error && <Plus data-icon="inline-start" />}{actionLabel}
              </Button>
            </EmptyContent>
          </Empty>
        )}
      </div>
    </>
  )
}
