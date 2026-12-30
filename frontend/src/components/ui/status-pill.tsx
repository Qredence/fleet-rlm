import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "cn"
import type { ComponentProps } from "react"
import { Badge } from "./badge"

const statusPillVariants = cva(
  "h-auto min-h-7 max-w-full flex-wrap justify-center gap-1.5 overflow-visible rounded-2xl px-3 py-1 text-center whitespace-normal [&>svg]:size-3.5!",
  {
    variants: {
      tone: {
        neutral: "border-border bg-muted text-foreground",
        destructive: "border-destructive/30 bg-destructive/10 text-destructive",
      },
    },
    defaultVariants: {
      tone: "neutral",
    },
  }
)

function StatusPill({
  className,
  tone = "neutral",
  ...props
}: Omit<ComponentProps<typeof Badge>, "variant"> &
  VariantProps<typeof statusPillVariants>) {
  return (
    <Badge
      data-slot="status-pill"
      variant={tone === "destructive" ? "destructive" : "outline"}
      className={cn(statusPillVariants({ tone }), className)}
      {...props}
    />
  )
}

// oxlint-disable react/only-export-components -- Matches shadcn ui primitive exports.
export { StatusPill, statusPillVariants }
