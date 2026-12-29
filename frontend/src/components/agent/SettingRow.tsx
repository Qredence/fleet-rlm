import type { ReactNode } from 'react'
import { Field, FieldDescription, FieldLabel } from '@/components/ui/field'

/** One setting: its name and description, with the control beside them. */
export function SettingRow({ label, description, id, children }: {
  label: string
  description?: ReactNode
  id?: string
  children: ReactNode
}) {
  return (
    <Field
      orientation="horizontal"
      className="justify-between gap-4 border-b border-border/60 py-4 last:border-b-0 @max-md:flex-col @max-md:items-start"
    >
      <div className="min-w-0 @md:flex-1">
        <FieldLabel htmlFor={id}>{label}</FieldLabel>
        {description && <FieldDescription id={id ? `${id}-description` : undefined}>{description}</FieldDescription>}
      </div>
      <div className="w-fit min-w-0 max-w-full @md:shrink-0">{children}</div>
    </Field>
  )
}
