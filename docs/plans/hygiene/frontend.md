# Frontend ownership and subtraction findings

Settings owns drafts and persists them through the API client. Chat uses the session hook and stream mapper to render persisted message parts. Optimization pages consume named job updates and polling recovery. The inspector and full diff share report interpretation. Keep gate verdicts separate from artifact availability.

| Owner and callers | Finding and disposition | Verification |
| --- | --- | --- |
| [Slider](../../../frontend/src/components/ui/slider.tsx) in [Settings](../../../frontend/src/components/agent/SettingsDialogBody.tsx) | The single production caller supplies a scalar, explicit default size, integer step and either pips or scrubber. The compact and range caller is a static rendering test. Remove compact-only props, engine and routing wrapper. | Render both shipped controls. Check label, keyboard, pointer, bounds, exact-entry synchronization and save. |
| [Select](../../../frontend/src/components/ui/select.tsx) | Settings and ChatGPT plan settings use groups. Provider forms and optimizer dialogs consume the interactive primitives. SelectLabel and SelectSeparator have no tracked callers. Remove these leaf exports. Retain trigger, item and group behavior. | Verify open, choose, close and focus return. Run make check-frontend. |
| [Banner](../../../frontend/src/components/ui/banner.tsx) | ActiveRunBanner supplies controlled open, low contrast, conditional dismissal and three action variants. Preserve status, cancel, log visibility and inspector navigation. Inspect fixed/high-contrast and animation paths before deletion. | Check running and terminal states, dismissal focus, log toggle and inspection. |
| Provider form and report views | Dialect metadata and shared report interpretation already have owners. File length alone supplies no deletion estimate. | Keep create/edit wire payload and legacy report tests. |

The private frontend builds an app through Vite. Search static and lazy imports, wrappers, JSX spreads and context defaults before removing exports. CSS and Vite configuration also consume packages. Check each removed import across the full project before changing the lockfile.
