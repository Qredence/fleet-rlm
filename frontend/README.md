# Fleet RLM frontend

Use Node.js `26.15.1` from the repository’s [`.node-version`](../.node-version) and pnpm `12.23.0` to match CircleCI. Check your active versions with `node --version` and `pnpm --version`.

Run `make dev-backend` from the repository root to start FastAPI on port 8000. Then run these commands from `frontend/`.

```sh
pnpm install --frozen-lockfile
pnpm dev
```

Vite forwards API requests to FastAPI in development and reloads the page as you edit. If the server requires a bearer token, enter it in **Settings → General → API Bearer Token**. The token is kept in the current browser tab's session storage.

Use `pnpm typecheck` to check the application and Vite configuration, and `pnpm build` to write the web app to `backend/web/`. The backend serves it from there, so `fleet-rlm serve` opens the whole app at one address.

## Design policy in lint

`pnpm lint` rejects new violations in product code under `src/`, including shared UI code. It compares with the same Git base as the existing lint ratchet: the merge base with `origin/main`, `HEAD^` on CircleCI main, or `FLEET_HYGIENE_BASE` when set. Existing occurrences are matched by file and syntax, including the enclosing JSX tags and static `data-slot`/`id` when present. Line shifts alone do not affect the match. Moving a violation to another file or a different JSX region can make it new.

- Use CSS classes, semantic tokens, or component variants for static appearance. The check looks for fixed JSX `style` values, including the fixed `fontWeights` presets. In JSX classes it recognizes literal palette or color values, including named colors and arbitrary color declarations like `[color:red]`, as well as arbitrary numeric typography and `transition-all`. It checks direct props, literal JSX spreads, conditional values, and literal class strings in `cn()` calls. Computed geometry such as measured width, Motion values, renderer-provided styles and CSS variables with runtime values still work. Only the sidebar registry's `sidebar-wrapper` slot can set its two fixed width variables inline.
- For text with a fixed weight, use the `weight-normal` and `weight-semibold` classes from `src/index.css` instead of an inline `fontWeights` style. They set the same variable-font values. `TableRow` styles a row without an `index` as a header, so give the body cells of a read-only table `weight-normal`.
- Use the matching `@/components/ui/*` wrapper instead of importing a covered Base UI primitive directly. The rule includes covered value imports from package subpaths and the umbrella entry, direct umbrella namespace access (including on an awaited literal import), and literal lazy imports and re-exports of wrapped families. Actual wrapper/adapter files can import the family they implement. Unwrapped families, utilities such as `useRender`, and type-only imports are allowed. The explicit mapping lives in `check-design.mjs`; update it when adding a wrapper.

The check uses Vite's TSX parser, not a source-text search. It does not evaluate arbitrary class helpers, follow imported style data, or infer UI behavior from classes. Use browser checks for layout, appearance and focus changes. Run the policy fixtures with `pnpm test check-design.test.mjs`.

## Markdown

Render Markdown through `src/components/Markdown.tsx`, which configures [Streamdown](https://streamdown.ai) for model output. It drops raw HTML and shows image descriptions instead of loading images. It also leaves out Streamdown's `harden` step, which blocks workspace links such as `artifacts/report.csv`; sanitizing still removes unsafe URL schemes.

Mermaid diagrams can reference remote images and styles in their own syntax. The Content Security Policy in `index.html` blocks those requests, so keep it when you change how images, fonts or styles load.

Shiki, KaTeX and Mermaid load with the first code block, formula or diagram. Import `@streamdown/code`, `@streamdown/math` and `@streamdown/mermaid` dynamically, because a static import adds them to every chat. The composer's loading beam (`border-beam`) and rainbow sweep (`glimm`) load the same way, on the first turn and the first pick of the featured model, and never with reduced motion. Python traces color their source through the same highlighter, `src/lib/code-highlighter.ts`.

## DOM tests

Vitest runs in Node by default. A test that renders interactive components opts into jsdom with a `// @vitest-environment jsdom` comment on its first line and imports `@/test/dom`, which cleans up after each test and stubs the layout APIs jsdom lacks. Use Testing Library queries by role and label, assert what the user sees, and stub `fetch` so the test runs offline.
