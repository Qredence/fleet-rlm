import type { Memory, Project, Skill } from './api'

export const memoryRun = (item: Memory) => item.source_run_id || item.origin_run_id

/** A memory waits for review until it is approved, and a procedure until it is shared with the project. */
export const needsReview = (item: Memory) => !item.approved || Boolean(memoryRun(item) && item.procedure_scope !== 'project')

/** The Skills a project's policy allows. A null allowlist allows every Skill. */
export const allowedSkills = (skills: Skill[], project: Project) =>
  skills.filter(({ name }) => !project.skill_allowlist || project.skill_allowlist.includes(name))
