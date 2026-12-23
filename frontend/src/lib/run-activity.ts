import type { RunActivity } from './messages'

const runtimeOperations = {
  sandbox: { running: 'Preparing Daytona sandbox', label: 'Sandbox setup' },
  worker: { running: 'Starting Python worker', label: 'Python worker startup' },
  skill_route: { running: 'Checking for a skill', label: 'Skill routing' },
  skill_context: { running: 'Supplying skill instructions', label: 'Skill instructions' },
  memory: { running: 'Checking Fleet memory', label: 'Fleet memory lookup' },
  project_catalog: { running: 'Listing project files', label: 'Project catalog' },
  project_search: { running: 'Searching project context', label: 'Project search' },
  project_excerpt: { running: 'Reading conversation', label: 'Project conversation' },
  project_file: { running: 'Opening project file', label: 'Project file' },
  predict: { running: 'Thinking', label: 'Model step' },
  model: { running: 'Calling model', label: 'Model call' },
  output_parse: { running: 'Parsing structured output', label: 'Structured output parse' },
  publish: { running: 'Publishing artifacts', label: 'Artifact publication' },
  omitted: { running: 'Recording activity', label: 'Additional activity' },
} satisfies Record<RunActivity['kind'], { running: string; label: string }>

function countLabel(count: number, singular: string, plural = `${singular}s`) {
  return `${count.toLocaleString()} ${count === 1 ? singular : plural}`
}

export function runActivityTitle(row: RunActivity): string {
  const operation = runtimeOperations[row.kind]
  const label = row.error === 'xml_output' ? 'XML output parse' : operation.label
  const model = row.role === 'decision' ? 'decision model' : row.role === 'submodel' ? 'submodel' : 'primary model'
  if (row.status === 'running') {
    if (row.kind === 'project_file') return `Opening ${row.path} · revision ${row.revision}`
    return row.kind === 'model' ? `Calling ${model}` : operation.running
  }
  if (row.status === 'interrupted') return `${label} ${row.error === 'timeout' ? 'timed out' : 'interrupted'}`
  if (row.status === 'failed') return `${label} ${row.error === 'timeout' ? 'timed out' : 'failed'}`
  if (row.status === 'skipped') return `${operation.label} skipped`
  if (row.status === 'recovered') return row.error === 'xml_output' ? 'Recovered from XML parse error' : 'Recovered from structured output error'

  return completedTitle(row, model)
}

function tokenLabel({ input_tokens: input, output_tokens: output }: RunActivity) {
  return input != null && output != null && `${input.toLocaleString()} tokens in, ${output.toLocaleString()} out`
}

function memoryTitle(row: RunActivity) {
  const matches = [row.memories ? countLabel(row.memories, 'memory', 'memories') : '',
    row.procedures ? countLabel(row.procedures, 'procedure') : ''].filter(Boolean)
  return matches.length ? `Retrieved ${matches.join(' and ')}` : 'No matching memory'
}

function skillRouteTitle(row: RunActivity) {
  if (row.routing_unavailable) return 'Automatic skill selection unavailable'
  if (!row.skills?.length) return 'No skill selected'
  const pins = row.pinned_skills ?? (row.pinned ? row.skills : [])
  const automatic = row.skills.filter(name => !pins.includes(name))
  const groups = []
  if (pins.length) groups.push(`Pinned · ${pins.join(', ')}`)
  if (automatic.length) groups.push(`Selected · ${automatic.join(', ')}`)
  return groups.join(' | ')
}

function projectTitle(row: RunActivity) {
  switch (row.kind) {
    case 'project_catalog':
    case 'project_search': return `${runtimeOperations[row.kind].label} · ${countLabel(row.count ?? 0, 'match', 'matches')}${row.reused ? ' · reused' : ''}`
    case 'project_excerpt': return row.reused ? 'Reused conversation excerpt' : 'Read conversation excerpt'
    case 'project_file': return `${row.reused ? 'Reused' : 'Opened'} ${row.path} · revision ${row.revision}${row.historical ? ' · earlier version' : ''}`
  }
}

function completedTitle(row: RunActivity, model: string) {
  const project = projectTitle(row)
  if (project) return project
  const skills = row.skills?.join(', ')
  switch (row.kind) {
    case 'sandbox': return row.reused ? 'Reused Daytona sandbox' : 'Daytona sandbox ready'
    case 'worker': return 'Python worker ready'
    case 'skill_route': return skillRouteTitle(row)
    case 'skill_context': return `Supplied skill instructions · ${skills}`
    case 'memory': return memoryTitle(row)
    case 'model': return [`${row.cached ? 'Cache hit for' : 'Called'} ${model}`, row.model, tokenLabel(row)].filter(Boolean).join(' · ')
    case 'publish': return row.artifacts ? `Published ${countLabel(row.artifacts, 'artifact')}` : 'No new artifacts to publish'
    case 'omitted': return `${countLabel(row.omitted ?? 0, 'additional activity row')} omitted`
    default: return runtimeOperations[row.kind].label
  }
}
