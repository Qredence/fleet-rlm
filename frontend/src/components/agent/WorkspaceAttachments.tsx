import { FileText, FolderUp, RotateCw, X } from 'lucide-react'
import {
  Attachment, AttachmentAction, AttachmentActions, AttachmentContent, AttachmentDescription,
  AttachmentGroup, AttachmentMedia, AttachmentTitle,
} from '@/components/ui/attachment'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { WorkspaceFiles } from '@/hooks/use-workspace-files'

const attachmentLabels = {
  idle: 'Queued',
  uploading: 'Uploading…',
  done: 'In workspace',
  error: 'Upload failed',
}

function status({ state, error, share, saved }: WorkspaceFiles['attachments'][number]) {
  if (error) return `Upload failed. ${error}`
  if (state !== 'done' || !share) return attachmentLabels[state]
  return saved ? `In workspace · Saved to project as ${saved}` : 'In workspace · Not in the project yet'
}

export function WorkspaceAttachments({ attachments, canUpload, onRetry, onDismiss, onShare }: {
  attachments: WorkspaceFiles['attachments']
  canUpload: boolean
  onRetry: (id: number) => void
  onDismiss: (id: number) => void
  onShare?: (id: number) => void
}) {
  if (!attachments.length) return null
  return (
    <AttachmentGroup aria-label="Workspace attachments">
      {attachments.map((attachment) => {
        const { id, file, state, error, share, saved } = attachment
        return (
        <Attachment key={id} size="sm" state={state} className="w-64 flex-nowrap">
          <AttachmentMedia><FileText aria-hidden="true" /></AttachmentMedia>
          <AttachmentContent>
            <AttachmentTitle title={file.name} className="motion-reduce:shimmer-none">
              {file.name}
            </AttachmentTitle>
            <AttachmentDescription role="status" className={error || share ? 'whitespace-normal wrap-anywhere' : undefined}>
              {status(attachment)}
            </AttachmentDescription>
          </AttachmentContent>
          <AttachmentActions>
            {state === 'done' && share && !saved && onShare && (
              <Tooltip>
                <TooltipTrigger render={<AttachmentAction
                  type="button" aria-label={`Review saving ${file.name} to the project`} onClick={() => onShare(id)}
                />}>
                  <FolderUp />
                </TooltipTrigger>
                <TooltipContent>Review save to project</TooltipContent>
              </Tooltip>
            )}
            {state === 'error' && (
              <Tooltip>
                <TooltipTrigger render={<AttachmentAction
                  type="button" aria-label={`Retry upload of ${file.name}`}
                  disabled={!canUpload} onClick={() => onRetry(id)}
                />}>
                  <RotateCw />
                </TooltipTrigger>
                <TooltipContent>Retry upload</TooltipContent>
              </Tooltip>
            )}
            {(state === 'done' || state === 'error') && (
              <Tooltip>
                <TooltipTrigger render={<AttachmentAction
                  type="button" aria-label={`Dismiss ${file.name}`} onClick={() => onDismiss(id)}
                />}>
                  <X />
                </TooltipTrigger>
                <TooltipContent>Dismiss</TooltipContent>
              </Tooltip>
            )}
          </AttachmentActions>
        </Attachment>
        )
      })}
    </AttachmentGroup>
  )
}
