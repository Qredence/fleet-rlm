// @vitest-environment jsdom
import '@/test/dom'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import type { FleetApi, Project, Skill, SkillDetail } from '@/lib/api'
import type { ContextPlace } from '@/lib/context-place'
import { ProjectContext } from './ProjectContext'

Element.prototype.getAnimations ??= () => []

const project: Project = {
  id: 'p1',
  name: 'Quarterly',
  revision: 1,
  archived_at: null,
  created_at: '2026-12-01T00:00:00Z',
  instructions: '',
  skill_allowlist: null,
  default_pins: ['data-analysis'],
  policy_version: 0,
}

const skills: Skill[] = [
  { name: 'data-analysis', description: 'Analyze tabular datasets.' },
  { name: 'custom-skill', description: 'Project-specific workflow.' },
]

function fakeApi(overrides: Partial<FleetApi> = {}) {
  return {
    listSkills: vi.fn(async () => skills),
    projectSkills: vi.fn(async () => ['custom-skill']),
    listMemories: vi.fn(async () => []),
    searchProject: vi.fn(async () => []),
    getSkill: vi.fn(async (name: string): Promise<SkillDetail> => ({
      name,
      description: skills.find((item) => item.name === name)?.description ?? '',
      body: `## ${name} guide\n\nFollow the verified checklist.`,
    })),
    removeProjectSkill: vi.fn(async () => {}),
    downloadProjectFile: vi.fn(async () => {}),
    editMemory: vi.fn(async () => ({})),
    deleteMemory: vi.fn(async () => {}),
    ...overrides,
  } as unknown as FleetApi
}

function Harness({ api, initialPlace = { kind: 'skills' }, target = project }: { api: FleetApi; initialPlace?: ContextPlace; target?: Project }) {
  const [place, setPlace] = useState<ContextPlace>(initialPlace)
  return (
    <MemoryRouter>
      <TooltipProvider>
        <ProjectContext
          api={api}
          project={target}
          files={{ page: { revision: 1, files: [] }, error: '', refresh: vi.fn(), history: vi.fn(async () => []) }}
          place={place}
          onPlaceChange={setPlace}
          onOpenFile={vi.fn()}
          onCloseFile={vi.fn()}
          onRecompute={vi.fn()}
          selected={new Map()}
          onToggle={vi.fn()}
        />
      </TooltipProvider>
    </MemoryRouter>
  )
}

const trail = () => within(screen.getByRole('navigation', { name: 'Context path' }))
  .getAllByRole('listitem')
  .map((step) => step.textContent)

describe('ProjectContext skills inspection', () => {
  it('opens a skill in the panel, renders its markdown body, and restores focus on breadcrumb back', async () => {
    const api = fakeApi()
    const user = userEvent.setup()
    render(<Harness api={api} />)

    await user.click(await screen.findByRole('button', { name: 'Open Skill data-analysis' }))

    expect(trail()).toEqual(['All files', 'Skills', 'data-analysis'])
    expect(api.getSkill).toHaveBeenCalledWith('data-analysis', expect.any(AbortSignal), project.id)
    const article = await screen.findByRole('article', { name: 'Skill data-analysis' })
    expect(within(article).getByText('/data-analysis')).toBeTruthy()
    expect(within(article).getByText('Analyze tabular datasets.')).toBeTruthy()
    expect(await within(article).findByText('Follow the verified checklist.')).toBeTruthy()

    await user.click(within(screen.getByRole('navigation', { name: 'Context path' })).getByRole('button', { name: 'Skills' }))
    expect(trail()).toEqual(['All files', 'Skills'])
    await waitFor(() => {
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Open Skill data-analysis' }))
      expect(document.activeElement?.getAttribute('data-files-focus')).toBe('skill:data-analysis')
    })
  })

  it('removes a project-owned skill without opening its detail, and navigates back when removed from detail', async () => {
    const api = fakeApi()
    const user = userEvent.setup()
    render(<Harness api={api} />)

    await user.click(await screen.findByRole('button', { name: 'Remove custom-skill' }))
    const dialog = within(await screen.findByRole('alertdialog'))
    expect(dialog.getByText('Remove custom-skill?')).toBeTruthy()
    expect(api.getSkill).not.toHaveBeenCalled()

    await user.click(dialog.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(trail()).toEqual(['All files', 'Skills'])
    expect(api.getSkill).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Open Skill custom-skill' }))
    const article = await screen.findByRole('article', { name: 'Skill custom-skill' })
    await user.click(within(article).getByRole('button', { name: 'Remove custom-skill' }))

    const confirm = within(await screen.findByRole('alertdialog'))
    await user.click(confirm.getByRole('button', { name: 'Remove' }))

    await waitFor(() => expect(api.removeProjectSkill).toHaveBeenCalledWith(project.id, 'custom-skill'))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(trail()).toEqual(['All files', 'Skills'])
  })

  it('shows an error with a working Retry button when loading a skill fails', async () => {
    const getSkill = vi.fn<FleetApi['getSkill']>()
      .mockRejectedValueOnce(new Error('Skill service unavailable'))
      .mockResolvedValueOnce({
        name: 'data-analysis',
        description: 'Analyze tabular datasets.',
        body: 'Recovered instructions.',
      })
    const api = fakeApi({ getSkill })
    const user = userEvent.setup()
    render(<Harness api={api} />)

    await user.click(await screen.findByRole('button', { name: 'Open Skill data-analysis' }))
    expect(await screen.findByText('Skill service unavailable')).toBeTruthy()

    await user.click(screen.getByRole('button', { name: 'Retry' }))
    const article = await screen.findByRole('article', { name: 'Skill data-analysis' })
    expect(await within(article).findByText('Recovered instructions.')).toBeTruthy()
    expect(getSkill).toHaveBeenCalledTimes(2)
  })

  it('hides Remove for an owned skill on an archived project in both list and detail views', async () => {
    const api = fakeApi()
    const user = userEvent.setup()
    const archived: Project = { ...project, archived_at: '2026-12-20T00:00:00Z' }
    render(<Harness api={api} target={archived} />)

    const open = await screen.findByRole('button', { name: 'Open Skill custom-skill' })
    expect(screen.queryByRole('button', { name: 'Remove custom-skill' })).toBeNull()

    await user.click(open)
    const article = await screen.findByRole('article', { name: 'Skill custom-skill' })
    expect(within(article).getByText('/custom-skill')).toBeTruthy()
    expect(within(article).queryByRole('button', { name: 'Remove custom-skill' })).toBeNull()
  })

  it('refreshes project Skills automatically when fleet-skills-changed is dispatched', async () => {
    const listSkills = vi.fn<FleetApi['listSkills']>()
      .mockResolvedValueOnce(skills)
      .mockResolvedValueOnce([...skills, { name: 'fresh-skill', description: 'Newly installed.' }])
    const projectSkills = vi.fn<FleetApi['projectSkills']>()
      .mockResolvedValueOnce(['custom-skill'])
      .mockResolvedValueOnce(['custom-skill', 'fresh-skill'])
    const api = fakeApi({ listSkills, projectSkills })
    render(<Harness api={api} />)

    expect(await screen.findByRole('button', { name: 'Open Skill custom-skill' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Open Skill fresh-skill' })).toBeNull()

    window.dispatchEvent(new Event('fleet-skills-changed'))
    expect(await screen.findByRole('button', { name: 'Open Skill fresh-skill' })).toBeTruthy()
  })
})
