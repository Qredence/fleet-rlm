# Frontend ownership and subtraction findings

Settings owns drafts and persists them through the API client. Chat uses the session hook and stream mapper to render persisted message parts. Optimization pages consume named job updates and polling recovery. The inspector and full diff share report interpretation. Keep gate verdicts separate from artifact availability.

| Owner and callers | Finding and disposition | Verification |
| --- | --- | --- |
| [Slider](../../../frontend/src/components/ui/slider.tsx) in [Settings](../../../frontend/src/components/agent/SettingsDialogBody.tsx) | The single production caller supplies a scalar, explicit default size, integer step and either pips or scrubber. The compact and range caller is a static rendering test. Remove compact-only props, engine and routing wrapper. | Render both shipped controls. Check label, keyboard, pointer, bounds, exact-entry synchronization and save. |
| [Select](../../../frontend/src/components/ui/select.tsx) | Settings and ChatGPT plan settings use groups. Provider forms and optimizer dialogs consume the interactive primitives. SelectLabel and SelectSeparator have no tracked callers. Remove these leaf exports. Retain trigger, item and group behavior. | Verify open, choose, close and focus return. Run make check-frontend. |
| [Banner](../../../frontend/src/components/ui/banner.tsx) | ActiveRunBanner supplies controlled open, low contrast, conditional dismissal and three action variants. Preserve status, cancel, log visibility and inspector navigation. Inspect fixed/high-contrast and animation paths before deletion. | Check running and terminal states, dismissal focus, log toggle and inspection. |
| Provider form and report views | Dialect metadata and shared report interpretation already have owners. File length alone supplies no deletion estimate. | Keep create/edit wire payload and legacy report tests. |

The private frontend builds an app through Vite. Search static and lazy imports, wrappers, JSX spreads and context defaults before removing exports. CSS and Vite configuration also consume packages. Check each removed import across the full project before changing the lockfile.

## Disposition at 9db4f066c

The lazy Settings dialog loads SettingsDialogBody, the sole application slider consumer. The [optimization page test](../../../frontend/src/pages/OptimizationPage.test.tsx) now renders the scalar pips and scrubber. The application has no registry or package entry point exporting the removed controls. The slider fell from 1,945 to 647 lines.

Settings uses select trigger and item icons for section and theme selection. The group wraps model options, and provider forms depend on the selection primitives. The two removed leaf components had no application, test or re-export consumer. The [active run banner](../../../frontend/src/components/optimization/ActiveRunBanner.tsx) uses the inline neutral fill, status tone, controlled open state and conditional dismissal, including the running state where dismissal is false. Removed fixed positioning, its slide animation and the high-contrast fill. Kept all three action styles and reduced-motion handling.

A local Chromium session mounted the real Settings dialog and active-run banner with a synthetic API. Both sliders accepted Home, End, ArrowRight and pointer input. Exact entry updated the slider and the save payload. Theme selection and Escape restored trigger focus. The banner opened logs, invoked inspection, opened and dismissed cancellation confirmation, and dismissed a completed job.
