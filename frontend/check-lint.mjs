import { execFileSync, spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, renameSync, rmSync, symlinkSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, resolve, join } from 'node:path'
import { newDesignViolations } from './check-design.mjs'

const designGuidance = {
  'static-jsx-style': 'Use a semantic class, token-backed stylesheet, or component variant for static styling.',
  'base-ui-bypass': 'Use the approved local primitive wrapper.',
}

const git = (...args) => execFileSync('git', args, { encoding: 'utf8' }).trim()
const base = process.env.FLEET_HYGIENE_BASE || (process.env.CIRCLE_BRANCH === 'main'
  ? git('rev-parse', 'HEAD^') : git('merge-base', 'HEAD', 'origin/main'))
const binary = resolve('node_modules/.bin/oxlint')
function diagnostics(cwd) {
  const result = spawnSync(binary, ['-W', 'complexity', '--format', 'json', 'src', 'vite.config.ts'], { cwd, encoding: 'utf8' })
  if (result.error || result.status !== 0) {
    throw Error(result.error?.message || result.stderr + result.stdout)
  }
  return JSON.parse(result.stdout).diagnostics
}
function counts(items) {
  const totals = new Map()
  for (const item of items) {
    const key = item.code.endsWith('(complexity)') ? item.code + ' ' + item.filename : item.code
    totals.set(key, (totals.get(key) || 0) + 1)
  }
  return totals
}
const directory = mkdtempSync(join(tmpdir(), 'fleet-lint-'))
try {
  const archive = execFileSync('git', ['-C', '..', 'archive', base + ':frontend'], { maxBuffer: 32 * 1024 * 1024 })
  execFileSync('tar', ['-xf', '-', '-C', directory], { input: archive })
  // Findings are counted per file, so a moved file keeps the count from its old path.
  const moves = git('diff', '--relative', '--find-renames', '--diff-filter=R', '--name-status', base, '--', '.')
  for (const move of moves.split('\n').filter(Boolean)) {
    const [, from, to] = move.split('\t')
    mkdirSync(dirname(join(directory, to)), { recursive: true })
    renameSync(join(directory, from), join(directory, to))
  }
  symlinkSync(resolve('node_modules'), join(directory, 'node_modules'), 'dir')
  const previous = counts(diagnostics(directory))
  const current = diagnostics(process.cwd())
  const complexity = current.filter(item => item.code.endsWith('(complexity)'))
  console.log('Frontend complexity findings above 20:', complexity.length)
  for (const [key, count] of counts(current)) {
    const limit = previous.get(key) || 0
    if (count > limit) {
      console.error(key, 'increased from', limit, 'to', count)
      process.exitCode = 1
    }
  }
  for (const { file, line, rule, detail } of newDesignViolations(directory, process.cwd())) {
    console.error(`${file}:${line}: ${rule} (${detail}). ${designGuidance[rule]}`)
    process.exitCode = 1
  }
} finally {
  rmSync(directory, { recursive: true, force: true })
}
