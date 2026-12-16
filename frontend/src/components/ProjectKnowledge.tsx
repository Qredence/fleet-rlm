import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { errorMessage, type FleetApi, type Project, type Memory, type Skill } from '@/lib/api'

export function ProjectKnowledge({ api, project, threadId }: { api: FleetApi; project: Project; threadId?: string }) {
  const [records, setRecords] = useState<Memory[]>([])
  const [owned, setOwned] = useState<string[]>([])
  const [skills, setSkills] = useState<Skill[]>([])
  const [query, setQuery] = useState('')
  const [hits, setHits] = useState<Awaited<ReturnType<FleetApi['searchProject']>>>([])
  const [error, setError] = useState('')
  const [refresh, setRefresh] = useState(0)

  useEffect(() => {
    const request = new AbortController()
    const { signal } = request
    async function read() {
      try {
        const [memories, available, installed] = await Promise.all([
          api.listMemories({ project_id: project.id, limit: 500 }, signal),
          api.listSkills(signal, project.id),
          api.projectSkills(project.id, signal),
        ])
        if (signal.aborted) return
        setOwned(installed)
        setRecords(memories.filter((item) => item.procedure_scope !== 'global'))
        setSkills(available.filter(({ name }) => !project.skill_allowlist || project.skill_allowlist.includes(name)))
      } catch (failure) {
        if (!signal.aborted) setError(errorMessage(failure))
      }
    }
    void read()
    return () => request.abort()
  }, [api, project, refresh])

  useEffect(() => {
    const request = new AbortController()
    const timer = setTimeout(() => {
      void api.searchProject(project.id, query, request.signal).then((items) => {
        if (!request.signal.aborted) setHits(items)
      }).catch((failure) => {
        if (!request.signal.aborted) setError(errorMessage(failure))
      })
    }, 250)
    return () => { clearTimeout(timer); request.abort() }
  }, [api, project.id, query, refresh])

  async function change(item: Memory, approve: boolean) {
    if (!approve && !window.confirm('Remove this memory from the project?')) return
    try {
      if (approve) await api.editMemory(item.id, (item.source_run_id || item.origin_run_id) ? { approved: true, procedure_scope: 'project' } : { approved: true })
      else await api.deleteMemory(item.id)
      setRefresh((value) => value + 1)
    } catch (failure) {
      setError(errorMessage(failure))
    }
  }

  return (
    <div className="flex flex-col gap-2 px-2 py-2 text-sm">
      {threadId && <details><summary>Instructions</summary><p className="whitespace-pre-wrap text-muted-foreground">{project.instructions || 'No project instructions'}</p></details>}
      <Input type="search" aria-label="Search project context" placeholder="Search files, memories and chats" maxLength={200} value={query} onChange={(event) => setQuery(event.target.value)} />
      <details open={Boolean(query)}>
        <summary>{query ? 'Search results' : 'Recent conversations'}</summary>
        {hits.filter((hit) => query || hit.kind === 'exchange').map((hit) => (
          <div className="my-2 wrap-anywhere" key={hit.id}>
            {hit.link ? <a className="underline" href={hit.link}>{hit.title}</a> : <strong>{hit.title}</strong>}
            <p className="text-xs text-muted-foreground">{hit.snippet}</p>
          </div>
        ))}
      </details>
      <details>
        <summary>Memories · {records.length}</summary>
        {records.map((item) => {
          const procedure = item.source_run_id || item.origin_run_id
          const review = !item.approved || (procedure && item.procedure_scope !== 'project')
          return (
            <div key={item.id} className="my-2 space-y-1 border-t pt-2 wrap-anywhere">
              <p className="text-xs text-muted-foreground">{procedure ? (review ? 'Review procedure' : 'Procedure') : review ? 'Review fact' : 'Fact'} · {item.session_id ? <a href={`#/sessions/${item.session_id}`} className="underline">Source thread</a> : `Deleted thread ${item.origin_session_id?.slice(-8)}`}</p>
              <p>{item.content}</p>
              {review && <Button size="xs" variant="outline" onClick={() => void change(item, true)}>Approve for project</Button>}
              <Button size="xs" variant="ghost" onClick={() => void change(item, false)}>Remove</Button>
            </div>
          )
        })}
      </details>
      <details>
        <summary>Available Skills · {skills.length}</summary>
        {owned.map((name) => (
          <div className="flex flex-wrap items-center gap-1" key={name}>
            <span className="wrap-anywhere">{name} · Project</span>
            <Button size="xs" variant="ghost" onClick={async () => {
              if (!window.confirm(`Remove ${name} from this project?`)) return
              try {
                await api.removeProjectSkill(project.id, name)
                setRefresh((value) => value + 1)
                window.dispatchEvent(new Event('fleet-skills-changed'))
              } catch (failure) { setError(errorMessage(failure)) }
            }}>Remove</Button>
          </div>
        ))}
        {skills.filter(({ name }) => !owned.includes(name)).map((item) => <p key={item.name} className="py-1 wrap-anywhere" title={item.description}>{item.name}{project.default_pins.includes(item.name) && ' · Default'}</p>)}
      </details>
      {error && <p role="alert" className="text-destructive">{error}</p>}
      <h3 className="font-medium">Files and saved results</h3>
    </div>
  )
}
