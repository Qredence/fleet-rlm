import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { expect, it } from 'vitest'
import { newDesignViolations } from './check-design.mjs'

function compare(before, after) {
  const root = mkdtempSync(join(tmpdir(), 'fleet-design-test-'))
  try {
    for (const [tree, files] of [['base', before], ['head', after]]) {
      mkdirSync(join(root, tree, 'src'), { recursive: true })
      for (const [file, contents] of Object.entries(files)) {
        const path = join(root, tree, 'src', file)
        mkdirSync(dirname(path), { recursive: true })
        writeFileSync(path, contents)
      }
    }
    return newDesignViolations(join(root, 'base'), join(root, 'head'))
  } finally {
    rmSync(root, { force: true, recursive: true })
  }
}

it('rejects new static product styles without rejecting computed geometry', () => {
  const diagnostics = compare({}, {
    'Pane.tsx': `
      export function Pane({ compact, width, style }) {
        return <div style={{ ...style, '--pane-width': width ?? '0px', width: compact ? (width ?? 0) : width, height: compact ? (width ?? 0) : 120, color: '#123456' }} />
      }
    `,
  })

  expect(diagnostics).toEqual([
    expect.objectContaining({ file: 'src/Pane.tsx', line: 3, rule: 'static-jsx-style', detail: 'height' }),
    expect.objectContaining({ file: 'src/Pane.tsx', line: 3, rule: 'static-jsx-style', detail: 'color' }),
  ])
})

it('checks standalone template interpolations and skips partial class tokens', () => {
  const diagnostics = compare({}, {
    'Pane.tsx': "export const Pane = ({ active, tone }) => <div className={`px-2 ${active ? 'bg-red-500' : 'bg-blue-500'} bg-${tone}-500 ${'text-red-500'}${tone}`} />",
  })

  expect(diagnostics.map(({ detail }) => detail)).toEqual(['bg-red-500', 'bg-blue-500'])
})

it('rejects literal lazy loads and re-exports of wrapped families, not unwrapped families', () => {
  const diagnostics = compare({}, {
    'Pane.tsx': `
      export { Tooltip as RawTooltip } from '@base-ui/react/tooltip'
      export const loadMenu = () => import('@base-ui/react/menu')
      export const loadAvatar = () => import('@base-ui/react/avatar')
      export const loadDialog = async () => (await import('@base-ui/react')).Dialog
      export const loadPopover = async () => (await import('@base-ui/react'))['Popover']
      export const loadUnwrapped = async () => (await import('@base-ui/react')).Avatar
    `,
  })
  expect(diagnostics.map(({ detail }) => detail)).toEqual([
    'Tooltip → @/components/ui/tooltip',
    'Menu → @/components/ui/dropdown-menu',
    'Dialog → @/components/ui/dialog',
    'Popover → @/components/ui/popover',
  ])
})

it('rejects only wrapped Base UI primitives, including aliases and root namespace access', () => {
  const diagnostics = compare({}, {
    'Pane.tsx': `
      import { Tabs as RawTabs, Avatar } from '@base-ui/react'
      import { Dialog as RawDialog } from '@base-ui/react/dialog'
      import * as BaseUI from '@base-ui/react'
      import { type TabsIndicatorProps, TabsTabDataAttributes } from '@base-ui/react/tabs'
      import { useRender } from '@base-ui/react/use-render'
      import { Tabs } from '@/components/ui/tabs'
      export const Pane = () => <BaseUI.Select.Root />
      export const Allowed = () => <BaseUI.Avatar.Root />
    `,
    'components/ui/tabs.tsx': `import { Tabs as Primitive } from '@base-ui/react/tabs'`,
    'components/ui/fake-wrapper.tsx': `import { Tabs } from '@base-ui/react/tabs'`,
  })

  expect(diagnostics).toEqual(expect.arrayContaining([
    expect.objectContaining({ file: 'src/Pane.tsx', line: 2, rule: 'base-ui-bypass', detail: 'Tabs → @/components/ui/tabs' }),
    expect.objectContaining({ file: 'src/Pane.tsx', line: 3, rule: 'base-ui-bypass', detail: 'Dialog → @/components/ui/dialog' }),
    expect.objectContaining({ file: 'src/Pane.tsx', line: 8, rule: 'base-ui-bypass', detail: 'Select → @/components/ui/select' }),
    expect.objectContaining({ file: 'src/components/ui/fake-wrapper.tsx', line: 1, rule: 'base-ui-bypass' }),
  ]))
  expect(diagnostics).toHaveLength(4)
})

it('rejects fixed optical weights and raw paint in JSX while allowing semantic layout and surface classes', () => {
  const diagnostics = compare({}, {
    'Pane.tsx': `
      import { fontWeights as weights } from '@/lib/font-weight'
      import { cn as classes } from '@/lib/utils'
      export function Pane({ active }) {
        return <h2
          style={{ fontVariationSettings: weights.semibold }}
          className={classes("mx-auto bg-background text-foreground", { 1: false }, active && "dark:hover:bg-red-500/60", "bg-[color:var(--surface)] text-[#123abc] bg-[rebeccapurple] [color:red] [border-color:rgb(0_0_0)] [color:var(--foreground)] bg-[cover] [grid-template-columns:subgrid]")}
        />
      }
    `,
    'Renderer.tsx': `
      export const Token = ({ token, lines }) => <span
        style={token.htmlStyle} className="text-(--shiki-light) dark:text-(--shiki-dark) grid-cols-[var(--tracks)]"
      />
      export const Motion = ({ width }) => <div style={{ '--pane-width': width + 'px' }} />
    `,
  })

  expect(diagnostics.map(({ rule, detail }) => [rule, detail])).toEqual([
    ['static-jsx-style', 'fontVariationSettings'],
    ['static-jsx-style', 'dark:hover:bg-red-500/60'],
    ['static-jsx-style', 'text-[#123abc]'],
    ['static-jsx-style', 'bg-[rebeccapurple]'],
    ['static-jsx-style', '[color:red]'],
    ['static-jsx-style', '[border-color:rgb(0_0_0)]'],
  ])
})

it('distinguishes moves between JSX ancestors in the same file from comment-only line shifts', () => {
  const before = `
    export const Pane = () => <main>
      <header><span style={{ color: 'red' }} /></header>
      <footer><span /></footer>
    </main>
  `
  expect(compare({ 'Pane.tsx': before }, {
    'Pane.tsx': before.replace('<header>', '{/* line shift */}\n <header>'),
  })).toEqual([])
  expect(compare({ 'Pane.tsx': before }, {
    'Pane.tsx': before.replace(" style={{ color: 'red' }}", '')
      .replace('<footer><span />', "<footer><span style={{ color: 'red' }} />"),
  })).toEqual([
    expect.objectContaining({ file: 'src/Pane.tsx', line: 4, rule: 'static-jsx-style', detail: 'color' }),
  ])
})

it('keeps grandfathered occurrences after line shifts, not after moving or adding them', () => {
  const legacy = `import { Dialog } from '@base-ui/react/dialog'
export const Pane = () => <div style={{ color: "red" }} />`

  expect(compare({ 'Old.tsx': legacy }, {
    'Old.tsx': '\n// unrelated line shift\n' + legacy.replace('"red"', "'red'"),
  })).toEqual([])

  const moved = compare({ 'Old.tsx': legacy }, { 'New.tsx': legacy })
  expect(moved.map(({ file, rule }) => [file, rule])).toEqual([
    ['src/New.tsx', 'base-ui-bypass'],
    ['src/New.tsx', 'static-jsx-style'],
  ])
  expect(compare({ 'Old.tsx': legacy }, {
    'Old.tsx': legacy.replace('<div style={{ color: "red" }} />',
      '<><div style={{ color: "red" }} /><div style={{ color: "red" }} /></>'),
  }).map(({ detail }) => detail)).toEqual(['color'])
  expect(compare({ 'Old.tsx': legacy }, {
    'Old.tsx': legacy.replace('color: "red"', 'color: "blue"'),
  }).map(({ detail }) => detail)).toEqual(['color'])
})

it('limits static sidebar geometry to the registry adapter and excludes test fixtures', () => {
  const diagnostics = compare({}, {
    'components/ui/sidebar.tsx': `
      export const Adapter = () => <div data-slot="sidebar-wrapper" style={{ '--sidebar-width': '16rem', color: 'red' }} />
      export const Other = () => <div style={{ '--sidebar-width': '16rem' }} />
    `,
    'AppSidebar.tsx': `export const App = () => <div data-slot="sidebar-wrapper" style={{ '--sidebar-width': '16rem' }} />`,
    'AppSidebar.test.tsx': `export const Test = () => <div style={{ color: 'red' }} />`,
  })
  expect(diagnostics.map(({ file, detail }) => [file, detail]).sort()).toEqual([
    ['src/AppSidebar.tsx', '--sidebar-width'],
    ['src/components/ui/sidebar.tsx', '--sidebar-width'],
    ['src/components/ui/sidebar.tsx', 'color'],
  ])
})

it('rejects a fixed local style object and inline JSX prop spread without resolving dynamic data', () => {
  const diagnostics = compare({}, {
    'Pane.tsx': `
      const tone = { color: 'red' } as const
      export const Fixed = () => <div style={tone} />
      export const Spread = () => <div {...{style: { fontWeight: 550 }, className: 'text-[11px]'}} />
      export const Dynamic = ({ tone }) => <div style={tone} />
    `,
  })
  expect(diagnostics.map(({ detail }) => detail)).toEqual(['fontWeight', 'text-[11px]'])
  expect(compare({}, {
    'Pane.tsx': `const tone = { color: 'red' } as const; export const Fixed = () => <div style={tone} />`,
  }).map(({ detail }) => detail)).toEqual(['color'])
})
