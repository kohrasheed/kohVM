# Open-source design tools that could improve vmtool's interface

Every tool here was checked against vmtool's constraints:
- **Fully offline:** no CDNs at runtime.
- **Server-rendered Jinja pages:** no JavaScript framework.
- **Strict security policy (CSP):** scripts and styles may only come from vmtool itself, with no inline styles.
- **System fonts only.**

**Fit:** ✅ fits as-is · ⚠ fits with a caveat · ✗ doesn't fit.

> Nothing here is installed. Adding any of these means downloading files into the project; I'd ask before each one. Star counts and versions come from search snapshots, so check the repository before adopting.

---

## Top picks

| # | Tool | What it would improve | Fit |
|---|---|---|---|
| 1 | **[tinykeys](https://github.com/jamiebuilds/tinykeys)** | Keyboard shortcuts for the review queue (`A` approve, `R` reject, `J`/`K` next), as the UX spec plans | ✅ ~650 bytes, no dependencies, served as a local file |
| 2 | **[table-sortable](https://github.com/aarongustafson/table-sortable)** | Click-to-sort columns on the findings and group tables; works without JavaScript and announces sort order to screen readers (`aria-sort`) | ✅ A dependency-free web component |
| 3 | **[htmx](https://github.com/bigskysoftware/htmx)** | Approve, reject or correct without a page reload; a live run-progress card; filters that update the table in place | ⚠ Copy the file into the project. Turn off its "eval" features, which need `unsafe-eval` under CSP |
| 4 | **[pa11y](https://github.com/pa11y/pa11y) + [pa11y-ci](https://github.com/pa11y/pa11y-ci)** | Automated accessibility checks of every page (contrast, labels, focus) in the test suite, using the axe engine too | ✅ A development tool; runs against the local dashboard |
| 5 | **[Adobe Leonardo](https://github.com/adobe/leonardo)** | Generates colour scales from a target contrast ratio, for tuning the light and dark palettes and any new severity or status colours | ✅ Used at design time only; Apache-2.0, ~2.2k stars |

---

## By category

### Design and prototyping (for the people designing)

| Tool | What it's for | Fit |
|---|---|---|
| **[Penpot](https://github.com/penpot/penpot)** | Open-source alternative to Figma. Designers can mock up new screens and share them. MPL-2.0, ~62k stars, actively maintained | ✅ Self-hostable (Docker), so it can run on the company network with no cloud |
| **Excalidraw, self-hosted** (e.g. [junkerderprovinz/excalidraw](https://github.com/junkerderprovinz/excalidraw), [excaliself](https://github.com/maciekzygmunt/excaliself)) | Quick hand-drawn wireframes of the UX spec's screens with the team | ✅ These builds keep fonts and icons on your own server; check that a fork is maintained before using it |

### Colour and design tokens

| Tool | What it's for | Fit |
|---|---|---|
| **[Adobe Leonardo](https://github.com/adobe/leonardo)** | Contrast-driven palettes (see top pick 5). A known issue: results can land slightly under the requested ratio, so keep our own contrast check | ✅ |
| **[Style Dictionary](https://github.com/amzn/style-dictionary)** | Turns one token file into the app's CSS, so the design system's `tokens.json` and `app.css` can never drift apart | ⚠ A build step (Node.js) at development time only; the output is a plain CSS file |
| **[Open Props](https://github.com/argyleink/open-props)** | A ready-made set of CSS variables (sizes, shadows, easing) | ⚠ Low value now that vmtool has its own tokens; useful only as a reference |

### Components for Jinja templates

| Tool | What it's for | Fit |
|---|---|---|
| **[JinjaX](https://github.com/jpsca/jinjax)** | Write each component (tile, badge, review card) once as a Jinja file and use it like an HTML tag. MIT, Python 3.11–3.14 | ✅ The same stack as vmtool; would make the templates cleaner and match the design system's component list |
| **[jinjax-ui](https://github.com/jpsca/jinjax-ui)** | Ready-made accessible components for JinjaX | ⚠ Check that its markup can follow our tokens and has no inline styles |
| **[basic-components](https://github.com/basicmachines-co/basic-components)** | Copy-paste components in the style of shadcn/ui for JinjaX | ⚠ Built on Tailwind, Alpine and htmx: a heavier stack and a CSS build step |

### Interactivity that works under a strict CSP

| Tool | What it's for | Fit |
|---|---|---|
| **[htmx](https://github.com/bigskysoftware/htmx)** | Partial page updates from plain HTML attributes (see top pick 3) | ⚠ Self-host the file; disable eval-based features |
| **[Alpine.js CSP build](https://alpinejs.dev/advanced/csp)** (`@alpinejs/csp`, [repo](https://github.com/alpinejs/alpine)) | Small UI behaviour: open the Correct form inline, bulk-select checkboxes, an in-page confirm panel | ⚠ The CSP build is required; it drops `x-model` and inline expressions, so components are registered in a JS file |
| **[tinykeys](https://github.com/jamiebuilds/tinykeys)** | Keyboard shortcuts (top pick 1) | ✅ |
| **[table-sortable](https://github.com/aarongustafson/table-sortable)** / **[sortable](https://github.com/tofsjonas/sortable)** / **[tablesort](https://github.com/tristen/tablesort)** | Sortable tables. `table-sortable` is the most accessible; `sortable` is the smallest ("add a class") | ✅ |

### Icons

| Tool | What it's for | Fit |
|---|---|---|
| **[Lucide](https://github.com/lucide-icons/lucide)** | 2,000+ consistent SVG icons; plain SVG files via `lucide-static`. ISC licence, ~26k stars | ⚠ The design system says *no decorative icons*. Use at most a few functional ones (download, search, open folder), copied in as local SVG files |

### Charts

| Tool | What it's for | Fit |
|---|---|---|
| **[pygal](https://github.com/Kozea/pygal)** | Python library that draws SVG charts on the server, with no JavaScript | ⚠ Its charts carry their own `<style>` block, which our CSP blocks when the SVG is inline. They would have to be served as image files, or stay with vmtool's own small SVG chart code (current approach, which already follows the design tokens) |

### AI design review

| Tool | What it's for | Fit |
|---|---|---|
| **[unslop](https://github.com/heydamir/unslop)** (heydamir) | A Claude Code / Codex skill that audits a screen for the "AI-generated look" (purple gradients, glows, emoji labels, shouty copy, uneven spacing). It proposes a design direction, then fixes the screen in passes: spacing, colour, icons, copy, type, layout, details, visuals, motion. Supports plain HTML/CSS. CC BY 4.0 | ⚠ Useful as a second-opinion review, run on a committed tree. Point it at the vmtool Design System so it stays calm and utilitarian, and skip its "visuals" pass (hero images from paid image services; it says dashboards rarely need one). Installing it is a Claude Code plugin you add yourself |

### Quality checks

| Tool | What it's for | Fit |
|---|---|---|
| **[pa11y](https://github.com/pa11y/pa11y) / [pa11y-ci](https://github.com/pa11y/pa11y-ci)** | Accessibility audits of every page (top pick 4). A comparison found axe and pa11y each catch issues the other misses, so run both engines | ✅ Development tool |
| **[BackstopJS](https://github.com/garris/backstopjs)** | Screenshot comparison: catches visual regressions when CSS or templates change, at set screen sizes and in dark mode | ✅ Development tool (headless Chrome) |

---

## Suggested order

1. **Quick wins that need no structural change:** tinykeys and table-sortable for review speed and table sorting. Then pa11y-ci, so the tests guard accessibility.
2. **When building the new UX** (`docs/ux-design.md`): htmx for no-reload decisions and live run progress, and the Alpine CSP build only if htmx can't cover a behaviour.
3. **When the template count grows:** JinjaX, to turn the design system's components into reusable template tags.
4. **For designers:** Penpot or Excalidraw self-hosted, plus Leonardo for colour work.
5. **Skipped for now:** Open Props, pygal and basic-components. They duplicate what vmtool has, or break the offline and CSP rules.
