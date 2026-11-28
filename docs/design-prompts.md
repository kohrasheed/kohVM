# Design prompts for the vmtool interface

There are two ready-to-paste prompts: one for **Claude Design** and one for **ChatGPT**. Both describe the same product, screens, rules and data, so the results can be compared side by side.

- **Claude Design** can open the design system directly: share the [vmtool Design System](https://claude.ai/artifact/9LuAhoMRui63Ze2HT7vN57) with the account you use there, then paste prompt 1.
- **ChatGPT** can't open that link, so prompt 2 carries the colours, type and components inline.

Copy everything inside a code block. Each prompt is complete on its own.

---

## 1. Claude Design

```text
Design the web interface for "vmtool", an internal tool for a Vulnerability Management (VM) team.
Use my design system "vmtool Design System" (https://claude.ai/artifact/9LuAhoMRui63Ze2HT7vN57): its principles,
tokens (light and dark), type styles and 13 components. Follow it exactly; where it is silent, extend it in its spirit
and list what you added.

WHAT THE TOOL DOES
Every week the VM team saves a master Excel sheet of vulnerability findings (about 2,000 rows) into an inbox folder.
vmtool splits it per support group, e-mails each group its findings through Outlook, sends the VM team a run report,
watches for replies, sends reminders, and asks the team to confirm guessed owners for rows that had a missing owner
or e-mail. One person on the VM team checks the dashboard a few minutes a day. The page must answer "what needs me?"
in under five seconds.

HARD CONSTRAINTS (the build depends on these)
- Fully offline: no web fonts, no CDNs, no images from the internet. System fonts only (Segoe UI on Windows).
- Server-rendered HTML pages (Python/Jinja templates) with one stylesheet. No JavaScript framework; charts are SVG drawn
  by the server. A strict Content-Security-Policy forbids inline styles and inline scripts.
- Desktop first (1366-1920 px wide), must still work at 400 px. Light and dark themes (follow the OS setting).
- Accessible: 4.5:1 text contrast in both themes, visible focus rings, meaning never shown by colour alone.

SCREENS TO DESIGN (one artboard per screen, light theme; then Overview and Review again in dark)
1. Overview - the latest weekly run. Top: a row of summary tiles in this order: Waiting for you (22, links to Review),
   Open findings (1,460), Critical open (235), Overdue vs SLA (213), Without ticket (54), New this cycle (20),
   Fixed since last (57), Groups replied (3 / 6), Held rows (39). Then: e-mail state per group (6 e-mailed, 3 replied,
   3 waiting, 0 reminders, 1 bounced address), open findings by severity (Critical 235, High 441, Medium 569, Low 755),
   status, exposure (External / Internal), environment (Production / DR / Development), ticket state, age against SLA
   (Critical 7 days, High 30, Medium 60, Low 90), a 12-week trend of open findings stacked by severity, and a table of the
   6 support groups with open/critical/overdue counts, e-mail state badge and reply date. Also show the line
   "Next master sheet: save it in C:\vmtool\data\inbox" near the top.
2. Support group page - e.g. "Database Operations" (owners Nasser Jamal, Lama Haddad): its tiles, its e-mail timeline
   (sent, reminder 1, reply from nasser.jamal@example.com), its charts, and its open findings table
   (severity, QDS, asset like PRD-DB-031, software like "PostgreSQL 13.9", fixed version, status, environment,
   exposure, first found, age with an "overdue" marker, ticket like INC4409876, owner).
3. Review queue - owner suggestions waiting for approval. Each card shows: confidence (high 0.90 / medium 0.70 / low),
   asset (DEV-INF-018 · Server · Development), what the sheet had (group, owner, broken e-mail "khalid.mansour(at)example"),
   why the row was held ("invalid owner e-mail"), the suggestion ("Endpoint Engineering / Bader Hamad /
   bader.hamad@example.com"), the reason in plain words ("Bader Hamad uses this address on other findings"), and
   Approve / Reject / Correct. Also: a group-name alias suggestion ("Network Ops" -> "Network Operations"), proposed
   pattern rules ("*-SEC-* -> Cybersecurity Operations, support 3"), an accuracy table, and recent decisions with
   "Mark misrouted" / "Confirm".
4. Cycles list and one cycle's detail - run status, totals, files to download, per-group e-mail state, held rows
   with reasons, and the stopped-run state: "Stopped: big change in size - Row count went from 61 to 2,000.
   Nothing was sent to support groups." with the button "This change is expected - run it" and the note
   "Drafts only (test mode)".
5. Run now - upload a sheet, choose "Full run" or "Split only", override checkboxes
   ("Accept a large change in row or group count"), and the test-mode explanation.
6. Login, and the empty Overview before the first run ("No results yet. Save the master sheet in this folder...").

ALWAYS PRESENT
- Top bar: "vmtool", nav Overview · Cycles · Run now · Review · Settings, user name, Log out.
- In test mode, a banner under the top bar: "Test mode. E-mails are only created as drafts; nothing is sent."

PRINCIPLES TO HONOUR
What needs the user comes first. Colour always means something. Severity colours and status colours are separate
vocabularies. Words carry meaning, colour only reinforces it. Say what happens in the user's words (no "cycle",
"tier 2", "dispatch" without explanation). The test/live mode is always visible. Built for scanning: dense tables,
tabular numbers. Offline always.

DON'T
No icons or emoji as decoration, no gradients, no illustrations, no rounded cards with a coloured left border
everywhere (the 3px stripe is only for tiles and review cards whose state is the point), no pie charts, no shadows on
cards, no marketing-style hero. Don't invent features beyond the screens above.

DELIVERABLES
The artboards above, plus a short note per screen: what the user sees first, what changed from a plain table layout
and why, and any component you added to the design system.
```

---

## 2. ChatGPT

```text
You are a senior product designer. Design the interface of an internal web tool called "vmtool". Give me, for each
screen below: (1) the layout as a wireframe description from top to bottom with exact content, (2) the component
choices with states, (3) the reasoning in 2-3 sentences. Then give one complete, static HTML + CSS mock of the
Overview page that follows every constraint below (no JavaScript), using the exact tokens given. Keep the CSS to one
stylesheet; no inline style attributes.

PRODUCT
A Vulnerability Management (VM) team receives a weekly Excel master sheet of ~2,000 vulnerability findings. vmtool
splits it per support group (6 groups, 15 owners), e-mails each group its findings via Outlook, sends the VM team a
run report, tracks replies, sends reminders, and asks the team to approve guessed owners for rows missing an owner or
e-mail. One VM analyst opens the dashboard a few minutes a day: it must answer "what needs me?" in five seconds.

HARD CONSTRAINTS
- Offline: no web fonts, CDNs or external images. Font stacks:
  UI "Segoe UI Variable Text","Segoe UI",system-ui,sans-serif; display "Segoe UI Variable Display","Segoe UI",
  system-ui,sans-serif; mono "Cascadia Mono",Consolas,monospace.
- Server-rendered pages (Jinja), one stylesheet, charts as server-drawn SVG, strict CSP (no inline styles/scripts).
- Desktop first (1366-1920 px) but must work at 400 px. Light and dark theme via prefers-color-scheme.
- WCAG: 4.5:1 text contrast in both themes, visible 2px focus rings, never colour alone for meaning.

TOKENS (light / dark)
surface #f3f5f8 / #12171e (page) · surface-raised #ffffff / #1a212b (cards, tables) · surface-sunken #e8edf3 / #0e1218
(table headers, code) · line #d3dae3 / #2e3846 (hairlines) · line-strong #7f8c9d / #677486 (input borders) ·
ink #17202b / #e6ebf1 · ink-muted #4f5b6b / #9ca8b7 · brand #1f3864 / #0d1a2e (top bar) · on-brand #ffffff / #e6ebf1 ·
accent #2457a6 / #74a7f2 (links, primary buttons) · on-accent #ffffff / #0e1218 · focus #1f5fd1 / #8ab6f6.
Severity (only for findings): critical #b3261e / #f2776c · high #b85000 / #f59b48 · medium #b38500 / #e5bd3a
(fill only; text on it #17202b) · low #4c6a91 / #93b2d8.
Status (only for states of runs, e-mails, decisions), text / tint: ok #0b6e67 on #dff1ee (dark #53c4b8 on #123431) ·
warn #8a5300 on #fbefd8 (#e8b358 on #3a2c12) · danger #b3261e on #fbe5e3 (#f2776c on #3d1b19) ·
info #2457a6 on #e3ecf8 (#74a7f2 on #172a45) · neutral ink-muted on #e8edf3 (#232c37).
Chart categories without meaning: #2457a6 #3d8a5c #7a5fb0 #b06b2c #3e8c9a #7b8593.
Type: page title 22/28 600 display · card title 15/20 600 display · KPI 28/32 650 display tabular · body 14/20 ·
table 13/18 · label 12/16 600 uppercase +0.04em · caption 12/16. Spacing 4/8/12/16/24/32. Radius 4 (badges),
6 (buttons, inputs), 8 (cards, tiles). Shadow only on the sticky top bar.

COMPONENTS
Top bar (navy; nav Overview · Cycles · Run now · Review · Settings; user; Log out) · Test-mode banner (warn tint:
"Test mode. E-mails are only created as drafts; nothing is sent.") · Stat tile (number + short label; optional 3px
inset stripe: critical, danger, ok, warn) · Card (one question per card, titled) · Horizontal bar chart (value printed
at bar end) · Stacked column trend (12 weeks, severity order) · Data table (sticky uppercase header, right-aligned
tabular numbers, overdue row tinted danger AND marked "overdue") · Status badge (word on tint) · Severity chip
(10px square swatch + word) · Buttons (primary, secondary, danger for real sends, link) · Form field with visible
label and hint · Review card · Stop notice (danger tint, title, reason, next-step button).

SCREENS
1. Overview: tiles in order - Waiting for you 22 (links to Review), Open findings 1,460, Critical open 235,
   Overdue vs SLA 213, Without ticket 54, New this cycle 20, Fixed since last 57, Groups replied 3 / 6, Held rows 39.
   The line "Next master sheet: save it in C:\vmtool\data\inbox". Cards: e-mail state (6 e-mailed, 3 replied,
   3 waiting, 1 bounced), open by severity (235 / 441 / 569 / 755), status, exposure, environment, ticket state,
   age vs SLA (Critical 7 d, High 30, Medium 60, Low 90), 12-week trend, and a table of the 6 groups
   (Application Support, Asset IT Infrastructure Operations, Cybersecurity Operations, Database Operations,
   Endpoint Engineering, Network Operations) with open/critical/overdue/e-mail state/replied date.
2. Support group page ("Database Operations"): tiles, e-mail timeline, charts, open findings table
   (severity, QDS, asset PRD-DB-031, software "PostgreSQL 13.9", fixed version, status, environment, exposure,
   first found, age + "overdue", ticket INC4409876, owner).
3. Review queue: suggestion cards (confidence badge high 0.90; asset DEV-INF-018 · Server · Development; sheet had
   "khalid.mansour(at)example"; held because "invalid owner e-mail"; suggested "Endpoint Engineering / Bader Hamad /
   bader.hamad@example.com"; reason "Bader Hamad uses this address on other findings"; Approve / Reject / Correct),
   an alias suggestion ("Network Ops" -> "Network Operations"), proposed pattern rules, accuracy table, recent
   decisions with "Mark misrouted".
4. Cycle detail, including the stopped state "Stopped: big change in size - Row count went from 61 to 2,000.
   Nothing was sent to support groups." with button "This change is expected - run it" and note
   "Drafts only (test mode)".
5. Run now (upload, Full run / Split only, "Accept a large change in row or group count").
6. Login and the empty first-run Overview.

PRINCIPLES
What needs the user comes first · colour always means something · severity and status are separate colour
vocabularies · words carry meaning, colour only reinforces it · plain user words (avoid "cycle", "tier 2",
"dispatch" without explanation) · test/live mode always visible; real-send buttons say their scope
("Send to 6 groups") · built for scanning · offline always.

DON'T
No decorative icons or emoji, gradients, illustrations, pie charts, card shadows, hero sections, or coloured
left-border stripes on every card (stripes only on tiles and review cards). Don't add features not listed.
```

---

### Tips

- **Ask both for the same screen first, usually the Overview**, so you can compare them directly.
- **Bring back what you like.** Paste the result (or a screenshot) into this chat and say what to adopt. I'll apply it to the dashboard and update the design system so the two stay in step.
- **Keep the constraints when you iterate.** If a design tool suggests web fonts, icon libraries or JavaScript charts, they won't work offline under the tool's security policy.
