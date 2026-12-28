import { ChevronRight, Download, FileText, Folder } from 'lucide-react'
import { useState } from 'react'
import { cn } from 'cn'
import { Button } from '@/components/ui/button'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { buildFileTree, formatFileSize, type FileTreeNodeData } from '@/lib/file-tree'
import type { WorkspaceFileEntry } from '@/lib/messages'

type FileActions = { preview: (path: string) => void; download: (path: string) => void }

function FileTreeNode({ node, preview, download }: FileActions & { node: FileTreeNodeData }) {
  const [expanded, setExpanded] = useState(true)
  // An open folder stops clipping once settled, so focus rings stay visible.
  const [toggling, setToggling] = useState(false)

  if (node.type === 'file') {
    return (
      <div className="flex min-w-0 items-center gap-0.5 rounded-md">
        <Button
          className="min-w-0 flex-1 justify-start rounded-md text-left [--press-scale:1]"
          variant="ghost"
          size="sm"
          title={`${node.path} (${formatFileSize(node.sizeBytes)})`}
          aria-label={`Preview ${node.path}`}
          onClick={() => preview(node.path)}
        >
          <FileText data-icon="inline-start" />
          <span className="min-w-0 flex-1 truncate">{node.name}</span>
          <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">
            {formatFileSize(node.sizeBytes)}
          </span>
        </Button>
        <Button
          variant="ghost"
          size="icon-sm"
          title={`Download ${node.name}`}
          aria-label={`Download ${node.path}`}
          onClick={() => download(node.path)}
        >
          <Download />
        </Button>
      </div>
    )
  }

  return (
    <Collapsible open={expanded} onOpenChange={(open) => {
      setExpanded(open)
      setToggling(true)
    }}>
      <CollapsibleTrigger
        render={<Button variant="ghost" size="sm" className="group w-full justify-start rounded-md [--press-scale:1]" />}
      >
        <ChevronRight className="transition-transform duration-(--motion-slow) ease-(--motion-ease) group-aria-expanded:rotate-90 motion-reduce:transition-none" />
        <Folder />
        <span className="truncate">{node.name}</span>
      </CollapsibleTrigger>
      <CollapsibleContent
        className={cn(
          'ml-3 border-l pl-1.5',
          !toggling && 'h-auto overflow-visible opacity-100 transition-none',
        )}
        onTransitionEnd={(event) => {
          if (expanded && event.target === event.currentTarget && event.propertyName === 'height') setToggling(false)
        }}
      >
        {[...node.children].map(([name, child]) => (
          <FileTreeNode key={name} node={child} preview={preview} download={download} />
        ))}
      </CollapsibleContent>
    </Collapsible>
  )
}

export function FileTree({ files, preview, download }: FileActions & { files: WorkspaceFileEntry[] }) {
  const roots = buildFileTree(files)
  return (
    <div className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-0.5">
      {[...roots].map(([name, node]) => (
        <FileTreeNode key={name} node={node} preview={preview} download={download} />
      ))}
    </div>
  )
}
