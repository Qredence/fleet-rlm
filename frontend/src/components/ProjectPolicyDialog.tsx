import { useEffect, useId, useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog'
import { Field, FieldDescription, FieldGroup, FieldLabel, FieldLegend, FieldSet } from '@/components/ui/field'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { ApiError, errorMessage, type FleetApi, type Project, type ProjectPolicy, type Skill } from '@/lib/api'

const instructionBytes = 2048
const maxDefaults = 8
const encoder = new TextEncoder()

type SkillUse = 'off' | 'auto' | 'always'
type Uses = ReadonlyMap<string, SkillUse>

function initialUses(project: Project, skills: Skill[]): Uses {
  const allowed = project.skill_allowlist
  return new Map(skills.map(({ name }): [string, SkillUse] => [
    name,
    project.default_pins.includes(name) ? 'always' : allowed === null || allowed.includes(name) ? 'auto' : 'off',
  ]))
}

function toPolicy(instructions: string, allowAll: boolean, uses: Uses, previous: string[] | null): ProjectPolicy {
  const listed = [...uses.keys()]
  // Keep allowed Skills this host does not offer right now, such as one waiting for its key.
  const unlisted = (previous ?? []).filter((name) => !uses.has(name))
  return {
    instructions,
    skill_allowlist: allowAll ? null : [...listed.filter((name) => uses.get(name) !== 'off'), ...unlisted],
    default_pins: listed.filter((name) => uses.get(name) === 'always'),
  }
}

interface PolicyFormProps {
  api: FleetApi
  project: Project
  onSave: (project: Project, policy: ProjectPolicy) => Promise<void>
}

/** Edits the reviewed instructions and Skill policy that every new turn in the project starts with. */
export function ProjectPolicyDialog({ open, onClose, finalFocus, ...form }: PolicyFormProps & {
  open: boolean
  onClose: () => void
  finalFocus: () => HTMLElement | null
}) {
  const [busy, setBusy] = useState(false)
  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !busy) onClose() }}>
      <DialogContent finalFocus={finalFocus} className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Instructions and Skills</DialogTitle>
          <DialogDescription>
            New turns in this project&apos;s threads start with these. A turn that is already running keeps the version it started with.
          </DialogDescription>
        </DialogHeader>
        <PolicyForm {...form} busy={busy} setBusy={setBusy} onDone={onClose} />
      </DialogContent>
    </Dialog>
  )
}

function PolicyForm({ api, project: initial, onSave, busy, setBusy, onDone }: PolicyFormProps & {
  busy: boolean
  setBusy: (busy: boolean) => void
  onDone: () => void
}) {
  const [project, setProject] = useState(initial)
  const [conflict, setConflict] = useState(false)
  const [skills, setSkills] = useState<Skill[] | null>(null)
  const [loadError, setLoadError] = useState('')
  const [instructions, setInstructions] = useState(project.instructions)
  const [allowAll, setAllowAll] = useState(project.skill_allowlist === null)
  const [uses, setUses] = useState<Uses>(new Map())
  const [error, setError] = useState('')
  const id = useId()
  const bytes = encoder.encode(instructions).length
  const defaults = [...uses.values()].filter((use) => use === 'always').length

  useEffect(() => {
    const controller = new AbortController()
    api.listSkills(controller.signal, project.id).then((items) => {
      if (controller.signal.aborted) return
      // An unavailable default still applies until the reviewer explicitly changes it.
      const missing = project.default_pins.filter((name) => !items.some((skill) => skill.name === name))
      const choices = [...items, ...missing.map((name) => ({ name, description: 'Unavailable on this host' }))]
      setSkills(choices)
      setUses(initialUses(project, choices))
    }).catch((failure) => {
      if (!controller.signal.aborted) setLoadError(errorMessage(failure))
    })
    return () => controller.abort()
  }, [api, project])

  async function reload() {
    setBusy(true)
    try {
      const current = await api.getProject(project.id)
      setSkills(null)
      setProject(current)
      setInstructions(current.instructions)
      setAllowAll(current.skill_allowlist === null)
      setConflict(false)
      setError('')
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setBusy(false)
    }
  }

  async function submit() {
    if (conflict || busy || !skills || bytes > instructionBytes) return
    setBusy(true)
    setError('')
    try {
      await onSave(project, toPolicy(instructions, allowAll, uses, project.skill_allowlist))
      onDone()
    } catch (failure) {
      const stale = failure instanceof ApiError && failure.status === 409
      setConflict(stale)
      setError(stale
        ? 'These settings changed after you opened them. Reload to replace your draft with the latest settings.'
        : errorMessage(failure))
    } finally {
      setBusy(false)
    }
  }

  function toggleAll() {
    // Every Skill is allowed, so none can stay off.
    if (!allowAll) setUses((current) => new Map([...current].map(([name, use]): [string, SkillUse] => [name, use === 'off' ? 'auto' : use])))
    setAllowAll(!allowAll)
  }

  return (
    <form className="flex min-h-0 flex-col gap-4" onSubmit={(event) => {
      event.preventDefault()
      void submit()
    }}>
      <FieldGroup>
        <Field data-invalid={bytes > instructionBytes || undefined}>
          <FieldLabel htmlFor={`${id}-instructions`}>Instructions</FieldLabel>
          <Textarea
            id={`${id}-instructions`} aria-describedby={`${id}-size`} aria-invalid={bytes > instructionBytes || undefined}
            className="max-h-56 min-h-28" placeholder="For example: report amounts in euros and cite the source revision you used."
            value={instructions} onChange={(event) => setInstructions(event.currentTarget.value)}
          />
          <FieldDescription id={`${id}-size`}>
            <span className="tabular-nums">{bytes.toLocaleString()}</span> of {instructionBytes.toLocaleString()} bytes.
            Fleet follows them unless the task, a selected Skill or a tool limit requires otherwise.
          </FieldDescription>
        </Field>
        {/* A fieldset sizes to its content unless told otherwise, which would push the rows out of the dialog. */}
        <FieldSet className="min-w-0 gap-3">
          <FieldLegend variant="label">Skills</FieldLegend>
          <FieldDescription>
            Auto lets Fleet pick a Skill when a task needs it. Always adds it to every turn, up to {maxDefaults}.
            Project Skills stay in this project. Workspace Skills are shared across Fleet.
          </FieldDescription>
          <Switch label="Allow every Skill, including ones installed later" checked={allowAll} onToggle={toggleAll} disabled={busy} />
          {skills ? (
            <ul aria-label="Skills in this project" className="flex max-h-64 flex-col divide-y overflow-y-auto rounded-lg border">
              {skills.map((skill) => (
                <SkillUseRow
                  key={skill.name} skill={skill} use={uses.get(skill.name) ?? 'auto'} allowAll={allowAll}
                  full={defaults >= maxDefaults} disabled={busy}
                  onChange={(use) => setUses((current) => new Map(current).set(skill.name, use))}
                />
              ))}
            </ul>
          ) : loadError
            ? <Alert variant="destructive"><AlertDescription>{loadError}</AlertDescription></Alert>
            : <p className="text-sm text-muted-foreground">Loading Skills…</p>}
        </FieldSet>
      </FieldGroup>
      {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
      <DialogFooter>
        <DialogClose render={<Button type="button" variant="outline" disabled={busy} />}>Cancel</DialogClose>
        {conflict && <Button type="button" disabled={busy} onClick={() => void reload()}>Reload latest settings</Button>}
        <Button type="submit" disabled={busy || conflict || !skills || bytes > instructionBytes}>Save</Button>
      </DialogFooter>
    </form>
  )
}

function SkillUseRow({ skill, use, allowAll, full, disabled, onChange }: {
  skill: Skill
  use: SkillUse
  allowAll: boolean
  full: boolean
  disabled: boolean
  onChange: (use: SkillUse) => void
}) {
  return (
    <li className="flex items-center gap-3 px-3 py-2">
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm">{skill.name}</p>
        <p className="truncate text-xs text-muted-foreground">{skill.description}</p>
      </div>
      <ToggleGroup
        aria-label={`Use of ${skill.name}`} variant="outline" size="sm" spacing={0} disabled={disabled}
        value={[use]} onValueChange={([next]) => { if (next) onChange(next as SkillUse) }}
      >
        {!allowAll && <ToggleGroupItem value="off">Off</ToggleGroupItem>}
        <ToggleGroupItem value="auto">Auto</ToggleGroupItem>
        <ToggleGroupItem value="always" disabled={full && use !== 'always'}>Always</ToggleGroupItem>
      </ToggleGroup>
    </li>
  )
}
