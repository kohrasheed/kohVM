# Design brief: VM findings routing tool

This brief deliberately gives **no** layout, screen structure, navigation names, components, colours, fonts or example wording. It describes the purpose, the flow of work, and what each part of the interface must let people **know** and **do**. Every design decision is open.

Paste the block below into any design tool or assistant as-is.

---

```text
DESIGN BRIEF — VM findings routing tool (web interface)

Please design the interface from a blank page. There is no existing design to follow, no style guide and no
reference screens. Structure, navigation, naming, layout, components, visual style and wording are all your
decisions. Explain the reasoning behind your main choices.

────────────────────────────────────────
1. PURPOSE
────────────────────────────────────────
A Vulnerability Management (VM) team is responsible for making sure security vulnerabilities found on the
company's servers and devices get fixed by the teams that own them.

Every week the VM team receives one large spreadsheet listing all open vulnerability findings across the company
(typically around 2,000 rows). Each row is one vulnerability on one asset (server, workstation, network device),
with its severity, the affected software, the fix, dates, and which support group and person own the asset.

Before this tool, someone on the VM team split that spreadsheet by hand for each support group and emailed every
group its part, then followed up manually. This tool automates that: it takes the weekly spreadsheet, routes each
finding to the right group, emails each group its own findings, follows up with groups that don't respond, and
keeps a record of everything.

The interface exists so the VM team can trust the automation, step in where it needs a human, and report on
progress. The automation does the routine work; the interface is where people oversee it and decide.

────────────────────────────────────────
2. WHO USES IT
────────────────────────────────────────
- VM analyst (main user): checks in briefly most days, and spends longer on the day the weekly spreadsheet
  arrives. Knows vulnerabilities and the support groups well; is not interested in how the tool works inside.
- VM team lead / manager: looks less often; wants to know whether the backlog is shrinking, which groups are slow
  to respond, and whether fixes happen within the agreed time limits. Sometimes needs to share or print this.
- Support groups: never use the interface. They only receive emails with their findings attached.

Context: the tool runs on the VM team's own Windows PC next to Outlook (which sends the emails), with no
internet access. Sending a wrong or duplicate email to a support group is costly for the VM team's credibility.

────────────────────────────────────────
3. HOW THE WORK FLOWS
────────────────────────────────────────
A. The weekly spreadsheet arrives
   The analyst saves the spreadsheet into a folder the tool watches (or uploads it in the interface). The tool
   picks it up automatically within about a minute.

B. The tool checks the spreadsheet
   It verifies the file can be read and has the expected columns, removes exact duplicate rows, and compares it
   with the previous week. It STOPS the whole run and sends nothing if something looks wrong, for example:
   - the file can't be read, or required columns are missing;
   - this exact file was already processed before;
   - the number of rows or groups changed dramatically versus last week (e.g. 61 rows last week, 2,000 now);
   - too large a share of rows (default over 30%) can't be routed to anyone.
   A stopped run needs a human to either fix the file or confirm the change was expected and let it continue.

C. The tool works out who owns each finding
   A finding can be sent only if it has a support group, an owner, and a valid owner email. When something is
   missing or broken (blank owner, malformed email, blank group), the tool tries to work it out from evidence:
   past decisions, the same asset in earlier weeks, the same owner's address on other rows, a secondary
   "CMDB group" column, naming patterns of assets, or (optionally) a local AI model. Each such guess has a
   confidence (high / medium / low) and a reason in plain words.
   By default every guess waits for a person to approve, reject or correct it; until then that finding is held
   back and not emailed. Decisions are remembered, so the same case is handled automatically next time.
   The tool may also notice two spellings of the same group name and ask whether they are the same group, and
   may propose naming rules (e.g. all assets named "*-SEC-*" belong to one group) for a person to accept.

D. The tool prepares and sends
   For each support group it prepares a spreadsheet of that group's open findings and emails it to the group's
   owners (one email per group per week, never twice unless someone forces it). It also emails the VM team a
   summary report of the run.
   Test mode: until the team switches it off, the tool only creates draft emails and sends nothing. The team
   reviews the drafts, then switches to live sending.

E. The tool follows up
   Throughout the week it checks the mailbox. A group counts as "replied" when anyone replies to its email.
   Out-of-office auto-replies and bounced (undeliverable) emails are recognised and do not count as replies;
   bounces mean an owner's address is wrong. If a group doesn't reply within a set number of working days
   (default 5; working week Sunday-Thursday), a reminder goes out in the same email thread, up to a maximum
   number of reminders (default 2), optionally copying an escalation contact.

F. The next week
   When the next spreadsheet is processed, the previous week is closed. The tool compares the weeks: which
   findings are new, which carried over, which were fixed (gone or marked resolved).

What people must do in this flow: occasionally fix or confirm a stopped run; confirm or correct guessed owners;
watch replies and chase groups personally when needed; switch from test to live once; report to management.
Everything else happens without them.

────────────────────────────────────────
4. WHAT THE INTERFACE MUST COVER
────────────────────────────────────────
Organise these however you think best (one screen or many, any naming, any navigation). Each item says what a
person needs to KNOW or DO — not how it should look.

4.1 Main / home view
   Purpose: in a few seconds, tell the analyst whether anything needs them, and how this week is going.
   Must make it possible to know:
   - whether anything needs a human right now (guessed owners waiting, a stopped run, groups not replying,
     bounced addresses), and how many;
   - the state of the latest weekly run (in progress, done, stopped) and when the data is from;
   - the overall picture of open findings: how many, how severe, how many are past their fix deadline,
     how many have no ticket, what is new and what was fixed since last week;
   - how each support group is doing: open and severe findings, overdue findings, whether it was emailed,
     whether it replied, reminders sent, next reminder due;
   - whether the tool is in test mode or live;
   - whether the tool itself is running normally (it may have stopped watching the folder).
   Must make it possible to do: go straight to whatever needs attention.

4.2 Reviewing guessed owners (and other decisions)
   Purpose: let a person confirm or fix the tool's guesses quickly and confidently.
   For each guess, a person needs to see: the asset and finding details; what the spreadsheet originally said;
   why the row was held; the tool's suggestion (group, owner, email); its confidence; and the reason.
   Must make it possible to: approve; reject; correct (choose a group/owner, type an email); handle many guesses
   efficiently (there can be dozens a week); also decide on suggested group-name merges and proposed naming rules;
   later mark a past decision as wrong (e.g. the group said "not ours") or confirm it was right.
   After a decision a person should understand what happens next (e.g. the finding goes into this week's email,
   or next week's because that group was already emailed).
   Also useful: how often the guesses turned out right, by confidence level and by kind of evidence.

4.3 Support groups
   Purpose: answer "how is group X doing?" and support chasing a group.
   Must make it possible to: see all groups and find one; see a group's owners and their emails; its open
   findings (filterable by severity, overdue, no ticket, external exposure); its email history this week
   (sent, reminders, replies, out-of-office, bounces) and when the next reminder is due; its trend over weeks.
   Possible actions to consider: send a reminder now; record that a group replied by phone; copy owners' emails.

4.4 Weekly runs (history)
   Purpose: see what happened to each spreadsheet that was processed.
   Must make it possible to know, per run: when it ran, which file, the result (done / stopped / in progress),
   test or live, how many findings and groups, what changed versus the week before, which rows were held back
   and why, data problems found (e.g. the group column disagreeing with the CMDB group column), what was sent
   to whom, and to download the files produced (the per-group spreadsheets, the summary report).
   For a stopped run: understand why in plain words and take the next step (confirm the change was expected
   and continue, or provide a different file).

4.5 Adding a spreadsheet manually
   Upload a spreadsheet instead of using the folder; choose whether to email groups or only prepare the files;
   override the safety stops when the user knows a change is expected. Consider telling the user what will
   happen before anything runs.

4.6 Reporting for management
   Trends over recent weeks: open findings by severity, overdue findings, findings fixed vs new, how quickly
   groups respond and how many reminders they need, and how each group performs against the fix deadlines.
   Must be shareable or printable.

4.7 Settings
   Things a user may need to see or change: test vs live mode (going live should feel deliberate and safe),
   which mailbox sends, who is copied, reminder timing and limits, working days, the folder the tool watches,
   who can sign in, and whether guesses need approval or high-confidence guesses can be applied automatically.

4.8 Signing in
   Local accounts (username and password) for the VM team.

────────────────────────────────────────
5. DATA YOU CAN USE (real field names and sample values)
────────────────────────────────────────
Finding: severity (Critical / High / Medium / Low), worst QDS score 1-100, counts of critical/high/medium/low
  sub-findings, CVSS, software/package (e.g. "OpenSSH 8.9p1"), installed and fixed versions, recommended fix,
  CVE/QID identifiers, status (New / In Progress / Resolved / Risk Accepted — only New and In Progress are
  emailed), confirmed or potential, reported by (Defender, Qualys), first found and last found dates, exposure
  (External / Internal), asset name (e.g. "PRD-DB-031"), asset type, environment (Production / DR /
  Development), ticket reference (e.g. "INC4409876", may be blank) and ticket state, support group, owner,
  owner email, CMDB support group.
Fix deadlines from first found: Critical 7 days, High 30, Medium 60, Low 90.
Example week: 2,000 rows, 8 duplicates, 6 support groups, 15 owners, 1,460 findings to email, 39 held back
  (22 with a guess waiting for review), 235 critical, 213 past deadline, 20 new and 57 fixed vs last week,
  3 of 6 groups replied, 1 bounced address.
Example groups: Application Support; Asset IT Infrastructure Operations; Cybersecurity Operations;
  Database Operations; Endpoint Engineering; Network Operations.
Example guess: asset DEV-INF-018 had owner "Bader Hamad" with email "khalid.mansour(at)example"; the tool
  suggests bader.hamad@example.com because Bader Hamad uses that address on 41 other findings (high confidence).

────────────────────────────────────────
6. TECHNICAL CONSTRAINTS (facts about how it runs — not style guidance)
────────────────────────────────────────
- Runs fully offline in a browser on the local PC: no web fonts, no images or scripts from the internet.
- Pages are generated by a Python server; small amounts of JavaScript served by the tool itself are fine;
  the page must still be usable if scripts fail.
- Desktop screens first (1366-1920 px wide); should remain usable on a narrow screen.
- Must be accessible: sufficient contrast, full keyboard use, and never rely on colour alone to convey meaning.
- Light and dark appearance should both be considered.

────────────────────────────────────────
7. WHAT TO DELIVER
────────────────────────────────────────
1. Your proposed structure (how the areas above are organised and named) and why.
2. The main view and the guessed-owner review in detail; the other areas at least as wireframes.
3. How the key moments feel: a stopped run, switching from test to live, a group that never replies.
4. The visual direction you chose and why it suits this team and this job.
```

---

## Notes

- **The brief carries facts only:** real data, real rules and real constraints. These don't steer the design, but without them the designs would be generic.
- **It no longer contains:** screen names, tab names, tiles, cards, badges, colours, fonts, the design system link, or example interface wording. These were what made both tools reproduce the current design.
- **Start each tool in a fresh conversation** with no earlier prompts, files or screenshots of vmtool, so earlier context doesn't leak in.
