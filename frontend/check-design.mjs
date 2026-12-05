import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join, relative, sep } from 'node:path'
import { parseSync, Visitor } from 'vite'

const baseUI = '@base-ui/react'
// The first wrapper is the suggested import. Additional files own adapters of that same family.
const wrappers = {
  AlertDialog: ['alert-dialog'],
  Button: ['button'],
  Collapsible: ['collapsible'],
  Combobox: ['combobox'],
  Dialog: ['dialog', 'sheet'],
  Input: ['input'],
  Menu: ['dropdown-menu'],
  Popover: ['popover'],
  ScrollArea: ['scroll-area'],
  Select: ['select'],
  Separator: ['separator'],
  Slider: ['slider'],
  Switch: ['switch'],
  Tabs: ['tabs', 'fluid-tabs'],
  Toggle: ['toggle', 'toggle-group'],
  ToggleGroup: ['toggle-group'],
  Tooltip: ['tooltip'],
}
const primitiveFromPath = new Map(Object.entries(wrappers).map(([name]) => [
  `${baseUI}/${name.replace(/[A-Z]/g, (letter, index) => (index ? '-' : '') + letter.toLowerCase())}`,
  name,
]))
const palette = /^(?:white|black|(?:slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)-(?:50|[1-9]00|950))(?:\/.+)?$/
const paint = /^(?:bg|text|(?:border|divide)(?:-[xysetrbl])?|ring(?:-offset)?|inset-ring|outline|decoration|accent|caret|fill|stroke|(?:inset-)?shadow|from|via|to|placeholder)-/
const colorProperty = /^(?:(?:[\w-]+-)?color|background|fill|stroke):/
const rawColor = /^(?:#(?:[\da-f]{3,8})$|(?:rgba?|hsla?|oklch|oklab|lch|lab|hwb)\((?=[-.\d_]))/i
// CSS named colors, excluding contextual keywords such as currentColor and transparent.
const namedColors = new Set(`
  aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet
  brown burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue
  darkcyan darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange
  darkorchid darkred darksalmon darkseagreen darkslateblue darkslategray darkslategrey darkturquoise
  darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite forestgreen fuchsia
  gainsboro ghostwhite gold goldenrod gray green greenyellow grey honeydew hotpink indianred indigo
  ivory khaki lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
  lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue
  lightslategray lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon
  mediumaquamarine mediumblue mediumorchid mediumpurple mediumseagreen mediumslateblue mediumspringgreen
  mediumturquoise mediumvioletred midnightblue mintcream mistyrose moccasin navajowhite navy oldlace olive
  olivedrab orange orangered orchid palegoldenrod palegreen paleturquoise palevioletred papayawhip
  peachpuff peru pink plum powderblue purple rebeccapurple red rosybrown royalblue saddlebrown salmon
  sandybrown seagreen seashell sienna silver skyblue slateblue slategray slategrey snow springgreen
  steelblue tan teal thistle tomato turquoise violet wheat white whitesmoke yellow yellowgreen
`.trim().split(/\s+/))

function utilityName(token) {
  let start = 0
  let depth = 0
  for (let index = 0; index < token.length; index++) {
    const char = token[index]
    if (char === '[' || char === '(') depth++
    if (char === ']' || char === ')') depth--
    if (char === ':' && depth === 0) start = index + 1
  }
  return token.slice(start).replace(/^!|!$/g, '')
}

function hasStaticAppearance(token) {
  const utility = utilityName(token)
  if (utility === 'transition-all') return true
  if (/^(?:text|leading|tracking|font)-\[(?:length:|number:)?-?(?:\d|\.\d)/.test(utility)) return true
  const value = utility.replace(paint, '')
  if (value !== utility && palette.test(value)) return true
  const arbitrary = /^\[(.*)\](?:\/.+)?$/.exec(value)?.[1]
  if (!arbitrary || (value === utility && !colorProperty.test(arbitrary))) return false
  const color = arbitrary.replace(colorProperty, '')
  return namedColors.has(color.toLowerCase()) || rawColor.test(color)
}

function expression(node) {
  while (node && ['JSXExpressionContainer', 'ParenthesizedExpression', 'TSAsExpression', 'TSSatisfiesExpression',
    'TSNonNullExpression', 'TSTypeAssertion'].includes(node.type)) {
    node = node.expression
  }
  return node
}

function* alternatives(node, skip) {
  node = expression(node)
  if (!node || skip?.(node)) return
  if (node.type === 'ConditionalExpression') {
    yield* alternatives(node.consequent, skip)
    yield* alternatives(node.alternate, skip)
  } else if (node.type === 'LogicalExpression') {
    if (node.operator !== '&&') yield* alternatives(node.left, skip)
    yield* alternatives(node.right, skip)
  } else {
    yield node
  }
}

function staticValue(node, bindings) {
  node = expression(node)
  if (node.type === 'Identifier') {
    const initializer = expression(bindings.constants.get(node.name))
    if (initializer?.type === 'Literal') node = initializer
  }
  if (node.type === 'Literal' && ['number', 'string'].includes(typeof node.value)) {
    return JSON.stringify(node.value)
  }
  if (node.type === 'TemplateLiteral') {
    const values = node.expressions.map(item => staticValue(item, bindings))
    if (values.every(value => value !== undefined)) {
      if (!values.length) return JSON.stringify(node.quasis[0].value.cooked)
      return JSON.stringify([node.quasis.map(part => part.value.cooked), values])
    }
  }
  if (node.type === 'UnaryExpression' && ['+', '-'].includes(node.operator)) {
    const arg = staticValue(node.argument, bindings)
    if (arg !== undefined) return `${node.operator}${arg}`
  }
  if (node.type === 'BinaryExpression') {
    const left = staticValue(node.left, bindings)
    const right = staticValue(node.right, bindings)
    if (left !== undefined && right !== undefined) return `${left} ${node.operator} ${right}`
  }
  if (node.type === 'MemberExpression' && bindings.fontWeights.has(moduleBinding(node.object))) {
    const key = memberProperty(node)
    if (['normal', 'semibold', 'bold'].includes(key)) return `fontWeights.${key}`
  }
}

function* classStrings(node, helpers) {
  for (const value of alternatives(node)) {
    if (value.type === 'Literal' && typeof value.value === 'string') yield value.value
    if (value.type === 'CallExpression' && helpers.has(moduleBinding(value.callee))) {
      for (const arg of value.arguments) yield* classStrings(arg, helpers)
    }
    if (value.type === 'ArrayExpression') {
      for (const item of value.elements) yield* classStrings(item, helpers)
    }
    if (value.type === 'ObjectExpression') {
      for (const item of value.properties) {
        const key = propertyName(item)
        if (typeof key === 'string') yield key
      }
    }
    if (value.type === 'TemplateLiteral') {
      const parts = value.quasis.map(quasi => quasi.value.cooked ?? '')
      for (const [index, text] of parts.entries()) {
        let part = text
        if (index > 0) part = part.replace(/^\S+/, '')
        if (index < value.expressions.length) part = part.replace(/\S+$/, '')
        yield part
        if (index === value.expressions.length) continue
        const next = parts[index + 1]
        const startsToken = /\s$/.test(text) || (index === 0 && text === '')
        const endsToken = /^\s/.test(next) || (index + 1 === value.expressions.length && next === '')
        if (startsToken && endsToken) {
          for (const item of alternatives(value.expressions[index])) {
            if (item.type === 'Literal' && typeof item.value === 'string') yield item.value
          }
        }
      }
    }
  }
}

function propertyName(property) {
  if (property.type !== 'Property') return
  if (property.key.type === 'Literal') return property.key.value
  if (!property.computed) return property.key.name
}

function* objectProperties(node) {
  for (const value of alternatives(node)) {
    if (value.type !== 'ObjectExpression') continue
    for (const property of value.properties) {
      if (property.type === 'SpreadElement') {
        yield* objectProperties(property.argument)
      } else {
        const key = propertyName(property)
        if (typeof key === 'string') yield [key, property]
      }
    }
  }
}

function* styleAttributes(attributes) {
  for (const attr of attributes) {
    if (attr.type === 'JSXSpreadAttribute') {
      for (const [key, property] of objectProperties(attr.argument)) yield [key, property.value, property.start]
    } else {
      yield [attr.name.name, attr.value, attr.start]
    }
  }
}

function jsxName(node) {
  if (node.type === 'JSXMemberExpression') return `${jsxName(node.object)}.${jsxName(node.property)}`
  if (node.type === 'JSXNamespacedName') return `${node.namespace.name}:${node.name.name}`
  return node.name
}

function jsxIdentity(node) {
  const slot = node.attributes.find(attr => ['data-slot', 'id'].includes(attr.name?.name))?.value
  return [jsxName(node.name), expression(slot)?.value]
}

function moduleBinding(node) {
  if (!node) return
  if (node.type === 'Identifier' || node.type === 'JSXIdentifier') return node.name
  if (node.type === 'Literal' && typeof node.value === 'string') return node.value
}

function memberProperty(node) {
  if (node.computed && node.property.type !== 'Literal') return
  return moduleBinding(node.property)
}

function* bindingNames(node) {
  if (!node) return
  if (node.type === 'Identifier') yield node.name
  if (node.type === 'AssignmentPattern') yield* bindingNames(node.left)
  if (node.type === 'RestElement') yield* bindingNames(node.argument)
  if (node.type === 'ArrayPattern') {
    for (const item of node.elements) yield* bindingNames(item)
  }
  if (node.type === 'ObjectPattern') {
    for (const item of node.properties) yield* bindingNames(item.value ?? item.argument)
  }
}

function staticBindings(program, file) {
  // Only fold simple local consts when the name has no competing declaration in the file.
  const constants = new Map()
  const shadowed = new Set()
  function record(pattern, value) {
    for (const name of bindingNames(pattern)) {
      if (constants.has(name)) shadowed.add(name)
      constants.set(name, pattern.type === 'Identifier' ? value : undefined)
    }
  }
  function recordFunction(node) {
    record(node.id)
    for (const parameter of node.params) record(parameter)
  }
  new Visitor({
    VariableDeclaration(node) {
      for (const item of node.declarations) record(item.id, node.kind === 'const' ? item.init : undefined)
    },
    FunctionDeclaration: recordFunction,
    FunctionExpression: recordFunction,
    ArrowFunctionExpression: recordFunction,
    CatchClause(node) { record(node.param) },
    ClassDeclaration(node) { record(node.id) },
    ClassExpression(node) { record(node.id) },
  }).visit(program)
  for (const name of shadowed) constants.delete(name)

  const fontWeights = new Set()
  const classHelpers = new Set()
  const rootNamespaces = new Set()
  for (const node of program.body) {
    if (node.type !== 'ImportDeclaration' || node.importKind === 'type') continue
    const path = node.source.value
    const localPath = (path.startsWith('.') ? join(dirname(file), path) : path.replace(/^@\//, 'src/')).replace(/\.[jt]sx?$/, '')
    for (const item of node.specifiers) {
      if (item.importKind === 'type' || constants.has(item.local.name) || shadowed.has(item.local.name)) continue
      const imported = moduleBinding(item.imported)
      if (path === baseUI && item.type === 'ImportNamespaceSpecifier') rootNamespaces.add(item.local.name)
      if (localPath === 'src/lib/font-weight' && imported === 'fontWeights') fontWeights.add(item.local.name)
      if (['cn', 'src/lib/utils'].includes(localPath) && imported === 'cn') classHelpers.add(item.local.name)
    }
  }
  return { classHelpers, constants, fontWeights, rootNamespaces }
}

function registryGeometry(file, node, key) {
  return file === 'src/components/ui/sidebar.tsx'
    && ['--sidebar-width', '--sidebar-width-icon'].includes(key)
    && node.attributes.some(attr => attr.name?.name === 'data-slot' && attr.value?.value === 'sidebar-wrapper')
}

function runtimeGeometryFallback(key, node, bindings) {
  node = expression(node)
  return /^(?:--|(?:min|max)?(?:Width|Height)$|(?:width|height|top|right|bottom|left|inset\w*)$)/.test(key)
    && node.type === 'LogicalExpression'
    && ['??', '||'].includes(node.operator)
    && staticValue(node.left, bindings) === undefined
}

function violations(file, source) {
  const { program, errors } = parseSync(file, source)
  if (errors.length) throw Error(`${file}: could not parse design policy input: ${errors[0].message}`)

  const diagnostics = []
  const owner = []
  const jsxPath = []
  const bindings = staticBindings(program, file)
  function report(rule, detail, start, key) {
    const line = source.slice(0, start).split('\n').length
    diagnostics.push({ file, line, rule, detail, identity: JSON.stringify([rule, ...key]) })
  }
  function reportBypass(primitive, start, binding) {
    if (!Object.hasOwn(wrappers, primitive)) return
    const adapters = wrappers[primitive]
    if (adapters.some(name => file === `src/components/ui/${name}.tsx`)) return
    report('base-ui-bypass', `${primitive} → @/components/ui/${adapters[0]}`, start, [owner, primitive, binding])
  }
  function checkModule(node) {
    if (node.importKind === 'type' || node.exportKind === 'type') return
    const path = node.source?.value
    const family = primitiveFromPath.get(path)
    if (path !== baseUI && !family) return
    if (node.type === 'ExportAllDeclaration') {
      if (family) reportBypass(family, node.start, '*')
      else report('base-ui-bypass', 'Base UI wildcard re-export; export named local wrappers instead', node.start, ['*'])
    }
    for (const specifier of node.specifiers ?? []) {
      if (specifier.importKind === 'type' || specifier.exportKind === 'type') continue
      const primitive = moduleBinding(specifier.imported ?? (node.type === 'ExportNamedDeclaration' ? specifier.local : null))
        ?? (family && ['ImportNamespaceSpecifier', 'ImportDefaultSpecifier'].includes(specifier.type) ? family : undefined)
      if (path === baseUI || primitive === family) reportBypass(primitive, specifier.start, moduleBinding(specifier.exported ?? specifier.local))
    }
  }
  function checkNamespace(node) {
    const object = expression(node.object)
    if (object.type === 'AwaitExpression') {
      const awaited = expression(object.argument)
      if (awaited.type === 'ImportExpression' && awaited.source.value === baseUI) {
        reportBypass(memberProperty(node), node.start, 'await import()')
      }
    } else if (['Identifier', 'JSXIdentifier'].includes(object.type) && bindings.rootNamespaces.has(object.name)) {
      reportBypass(memberProperty(node), node.start, object.name)
    }
  }
  function checkStyles(node) {
    for (const [name, value, start] of styleAttributes(node.attributes)) {
      if (!value || (name !== 'style' && name !== 'className')) continue
      const expr = expression(value)
      const input = expr.type === 'Identifier' ? bindings.constants.get(expr.name) ?? expr : expr
      if (name === 'className') {
        for (const chunk of classStrings(input, bindings.classHelpers)) {
          for (const token of chunk.split(/\s+/).filter(hasStaticAppearance)) {
            report('static-jsx-style', token, start, [owner, jsxPath, token])
          }
        }
      } else {
        const literal = expression(input)
        if (literal.type === 'Literal' && typeof literal.value === 'string') {
          report('static-jsx-style', 'style', start, [owner, jsxPath, literal.value])
        }
        for (const [key, property] of objectProperties(input)) {
          if (registryGeometry(file, node, key)) continue
          for (const value of alternatives(property.value, branch => runtimeGeometryFallback(key, branch, bindings))) {
            const fixed = staticValue(value, bindings)
            if (fixed !== undefined) {
              report('static-jsx-style', key, Math.max(start, property.start), [owner, jsxPath, key, fixed])
            }
          }
        }
      }
    }
  }
  const visit = new Visitor({
    ImportDeclaration: checkModule,
    ExportNamedDeclaration: checkModule,
    ExportAllDeclaration: checkModule,
    ImportExpression(node) {
      if (node.source.type === 'Literal') {
        reportBypass(primitiveFromPath.get(node.source.value), node.start, 'import()')
      }
    },
    MemberExpression: checkNamespace,
    JSXMemberExpression: checkNamespace,
    FunctionDeclaration(node) { owner.push(node.id?.name) },
    'FunctionDeclaration:exit'() { owner.pop() },
    VariableDeclarator(node) { owner.push(node.id.name) },
    'VariableDeclarator:exit'() { owner.pop() },
    JSXElement(node) {
      jsxPath.push(jsxIdentity(node.openingElement))
      checkStyles(node.openingElement)
    },
    'JSXElement:exit'() { jsxPath.pop() },
  })
  visit.visit(program)
  return diagnostics
}

function* designViolations(root) {
  const src = join(root, 'src')
  const entries = readdirSync(src, { recursive: true, withFileTypes: true })
  for (const entry of entries) {
    if (!entry.isFile() || !/\.[cm]?[jt]sx?$/.test(entry.name) || /\.(test|spec)\./.test(entry.name)) continue
    const absolute = join(entry.parentPath, entry.name)
    const file = relative(root, absolute).split(sep).join('/')
    if (file.split('/').includes('__tests__')) continue
    yield* violations(file, readFileSync(absolute, 'utf8'))
  }
}

export function newDesignViolations(base, current) {
  const grandfathered = new Map()
  const fingerprint = item => `${item.file}:${item.identity}`
  for (const item of designViolations(base)) {
    const key = fingerprint(item)
    grandfathered.set(key, (grandfathered.get(key) ?? 0) + 1)
  }
  return [...designViolations(current)].filter(item => {
    const key = fingerprint(item)
    const remaining = grandfathered.get(key)
    if (!remaining) return true
    grandfathered.set(key, remaining - 1)
    return false
  })
}
