# vmtool: interface and UX design

This designs vmtool's interface from the start. It covers only what people see and do, not how the system is built. It does not assume today's screens; section 12 lists what changes.

---

## 1. The system, and what the interface is for

**The system.** Every week the Vulnerability Management (VM) team gets one large Excel sheet of vulnerability findings. vmtool splits it by support group, emails each group its own findings, sends the VM team a report, watches for replies, reminds groups that stay silent, and works out the owner when a row is missing one.

**The interface's job.** The automation does the work, so the interface is **not** a place to do the work. It is a place to:

1. **See** that everything is on track, in seconds.
2. **Decide** the few things the system can't decide alone.
3. **Fix** the rare run that stopped.
4. **Show** progress to others.

A good day in vmtool is a short visit: open it, see "nothing needs you", close it. The design succeeds when visits are short and decisions are confident.

---

## 2. Who uses it

| Person | How often | What they want | Device |
|---|---|---|---|
| **VM analyst** (primary) | Daily, 2–5 minutes; longer on the weekly sheet day | Know what needs them, approve owner guesses, chase silent groups, fix stopped runs | Windows desktop, wide screen, keyboard and mouse |
| **VM lead / manager** (secondary) | Weekly or monthly | Is the backlog shrinking? Who is slow? Are we within SLA? A view to show upward | Desktop, sometimes printed or PDF |
| **Support groups** | Never in the UI | They only receive email with their file | Outlook |

**Context that shapes the design:**
- **It runs on the VM team's PC, fully offline**, next to Outlook. It must feel as dependable as Outlook does.
- **Mistakes are costly:** emailing the wrong group, or emailing everyone twice, damages trust in the VM team. The interface must make sending feel safe and obvious.
- **Users aren't technical about the tool.** They know vulnerabilities and support groups, not "cycles", "tiers" or "dispatch".

---

## 3. Jobs to be done (ranked)

| # | When I… | I want to… | So that… |
|---|---|---|---|
| J1 | open vmtool | see immediately if anything needs me | I can get on with my day |
| J2 | the tool guessed an owner | confirm or fix it quickly, with the evidence in front of me | findings reach the right people |
| J3 | a group hasn't answered | see who, since when, and when the next reminder goes | I can chase personally if needed |
| J4 | this week's sheet didn't go through | understand why in plain words and fix it in one step | the week isn't lost |
| J5 | my manager asks how we're doing | show trends, SLA status and slow groups | I can report without making slides |
| J6 | someone asks about a group or server | find its findings and email history fast | I can answer on the spot |
| J7 | I'm ready to go live, or something changes | switch test/live mode or settings safely | nothing is sent by accident |

Every screen must serve one of these jobs. Anything that serves none is left out.

---

## 4. UX principles

These build on the [vmtool Design System](https://claude.ai/artifact/9LuAhoMRui63Ze2HT7vN57) principles and add the behaviour.

1. **Exceptions, not everything.** The home screen lists only what needs a person. Everything else is one click away.
2. **One main action per screen.** Each screen has one obvious next step, styled as the primary button. Other actions are secondary.
3. **Nothing is sent by surprise.** Any action that emails people says how many and to whom on the button ("Send reminder to Database Operations"), and asks once in the page itself. Test mode is visible on every screen.
4. **Explain, then offer the fix.** A problem is always shown as *what happened* + *what it means* + *the button that fixes it*.
5. **Evidence next to decisions.** When the user decides, everything needed is on the same card: no hunting in other pages.
6. **Same words everywhere.** The vocabulary in section 9 is used in every screen, email and message.
7. **Show freshness.** Every number says when it was true ("as of this morning's sheet", "checked for replies 4 minutes ago").
8. **Quiet when healthy.** Green or calm states are small. Problems are large. Colour signals meaning, never decoration.
9. **Keyboard-fast for repeated work.** Reviewing 30 owner guesses must be possible without the mouse.
10. **Offline and printable.** No web fonts or online assets; pages print cleanly for the manager.

---

## 5. Structure (navigation)

Five sections, named after jobs rather than system parts:

```
┌──────────────────────────────────────────────────────────────────────────────┐
│ vmtool   Today   Decisions (22)   Groups   Runs   Reports      ● TEST MODE  ⚙ │
└──────────────────────────────────────────────────────────────────────────────┘
```

| Section | Job | Contents |
|---|---|---|
| **Today** (home) | J1, J4 | What needs you, this week's run, group status board, health of the tool |
| **Decisions** | J2 | Owner guesses, group-name merges, proposed rules; with a count badge |
| **Groups** | J3, J6 | All support groups, then one page per group |
| **Runs** | J4, J6 | Every weekly sheet processed, with its report, files and emails; **Add a sheet** |
| **Reports** | J5 | Trends, SLA, response times, fixed vs new: printable |
| **⚙ Settings** (right) | J7 | Mode (test/live), mailbox, people and logins, schedule, reminders |

**Always visible in the header:**
- **A mode chip:** `● TEST MODE` (amber) or `● LIVE` (teal). Clicking it opens the mode page.
- **The Decisions count:** shown only when it's above zero.
- **A tool-health dot** (only when unhealthy): "vmtool isn't checking the inbox — it may be stopped".

**Global search** (`/` key): find a group, a server name, an owner or a ticket number, and jump to the result.

---

## 6. Core flows

### F1: The weekly sheet (the main flow)

1. **The analyst saves the sheet into the inbox folder**, or uses **Runs › Add a sheet**.
2. **Today shows a run card** for the new sheet with its progress: *Checking the sheet → Matching owners → Preparing group files → Emailing groups → Done*. Each step ticks off.
3. **When it finishes**, the card summarises:
   > **This week's sheet is done.** 1,460 open findings emailed to 6 groups (drafts — test mode). 39 rows couldn't be routed: **22 need your decision.**
   > `[Review 22 decisions]`  `View run`
4. **The run report email** arrives in the VM team's inbox with the same summary.

**Rule:** the run card stays on Today until the next sheet arrives. Last week's result is always one glance away.

### F2: A run stopped

1. **Today's top item turns red:**
   > **This week's sheet was stopped: it's much bigger than last week** (61 → 2,000 rows). Nothing was sent.
   > `[It's expected — run it]`  `Upload a different file`  `Details`
2. **"It's expected — run it"** opens a short in-page confirmation: "Run this file with the size change accepted? Groups will get **drafts** (test mode)." → `[Run it]` `Cancel`.
3. **Other stops get plain titles with fitting actions:**
   - *Already processed:* "This exact file was already sent on 28 Nov" → `Send again anyway` (with a warning).
   - *Unreadable file:* "This file couldn't be opened as Excel" → `Upload a different file`.
   - *Missing columns:* "The 'Owner mail' column is missing" → shows the expected column names.
   - *Too many unroutable rows:* "Over 30% of rows have no owner or group" → `Review rows`.

### F3: Owner decisions

The queue is a focused, keyboard-driven review:

1. **Decisions lists the cards with the most confident guesses first.** A filter bar offers *All · High confidence · Needs correction · Group-name merges · Rules*.
2. **Each card shows** the evidence and the guess (section 7.3). Keys: `A` approve, `R` reject, `C` correct, `J`/`K` next and previous.
3. **Bulk action:** "Approve all 14 high-confidence guesses" opens a review list first, then approves.
4. **After each decision, a one-line result appears in place:**
   - "Approved. **Included in Database Operations' email** (not sent yet)."
   - "Approved. Database Operations was already emailed this week, so **this goes out next week** · `Send now`."
5. **Learning is visible:**
   - "vmtool will use this for DEV-INF-018 automatically from now on."
   - When a pattern emerges, a new card proposes it: "All 3 approved `*-SEC-*` servers belong to Cybersecurity Operations — make this a rule?"

### F4: Chasing silent groups

1. **The status board on Today and Groups shows each group's state:** *Not sent · Sent · Replied · Reminder 1 sent · No reply after 2 reminders*. It also shows *days since email* and *next reminder*.
2. **A group page offers:**
   - `Send reminder now` (with in-page confirmation and the recipients listed);
   - `Mark as replied` (for a phone or Teams answer, with a note);
   - `Copy owners' emails`.
3. **Bounced addresses** show on the group with a fix action: "omar.qasim@… bounced · `Change owner email`".

### F5: Going live (test → live)

Going live is a short guided checklist, not a single toggle:

1. ✔ Drafts reviewed (link to last run's drafts)
2. ✔ Sending mailbox set (shows it) and Outlook reachable (checked live)
3. ✔ Test send to yourself received (`Send a test to me`)
4. → `[Switch to LIVE]` → confirmation: "From now on, groups get real emails. Current run: 6 groups ready to send — `Send now` or `Send with next sheet`."

Switching back to test is one click, and always allowed.

### F6: First use and empty states

- **No sheet yet.** Today shows one card: "Save your first master sheet here: `C:\vmtool\data\inbox` · or `Add a sheet`". It also lists the 3 setup checks from F5.
- **No decisions:** "Nothing to decide. vmtool routed every row by itself."
- **No reports yet:** "Reports appear after two weekly sheets, so there is something to compare."

### F7: Reporting to a manager

**Reports** is one scrollable page, designed to print on A4:
- **Backlog:** open findings and overdue over the last 12 weeks, by severity.
- **SLA:** the share of findings within SLA, by group and by severity.
- **Group responsiveness:** median days to first reply, number of reminders needed.
- **Movement:** new vs fixed per week.

A `Print / Save as PDF` button sits at the top. A date-range picker covers the last 4, 12 or 26 weeks.

---

## 7. Screens

Wireframes show structure, not visual style. Visual style comes from the design system.

### 7.1 Today (home)

**Purpose:** J1 and J4 in one glance.

```
┌ Header (mode chip, Decisions 22) ─────────────────────────────────────────────┐
│ Today                                          Sheet of 28 Nov · checked 4m ago│
│                                                                                │
│ NEEDS YOU (3)                                                                  │
│ ┌────────────────────────────────────────────────────────────────────────────┐ │
│ │ 22 owner guesses to confirm                              [Review]          │ │
│ │ 3 groups haven't replied for 6 working days              [See groups]      │ │
│ │ 1 email address bounced (Middleware)                     [Fix]             │ │
│ └────────────────────────────────────────────────────────────────────────────┘ │
│                                                                                │
│ THIS WEEK                                                                      │
│ ┌ Run card: done ✓  1,460 findings → 6 groups (drafts) · 39 held · View run ┐  │
│                                                                                │
│ ┌ 235 critical ┐┌ 213 overdue ┐┌ 3 / 6 replied ┐┌ 57 fixed ┐┌ 20 new ┐          │
│                                                                                │
│ GROUPS                                                                         │
│ Group                    Open  Critical  Overdue  Email state        Next      │
│ Application Support       314      41       52    ● Replied 29 Nov    —        │
│ Database Operations       247      38       47    ● Sent 3 days ago   Remind 3 Dec│
│ …                                                                              │
└────────────────────────────────────────────────────────────────────────────────┘
```

**Rules:**
- **"Needs you" is the hero.** When empty it collapses to one calm line: "Nothing needs you today. ✓ Last checked 4 minutes ago."
- **Number tiles are a short row of at most 5,** each clickable to the filtered list.
- **The group board is sorted by urgency:** overdue critical first, then no reply.

### 7.2 Run card / Run detail

**Purpose:** J4 and J6. What happened to one sheet.
- **Header:** file name, date, result (*Done* · *Stopped* · *Sending…*), mode (drafts or sent).
- **Timeline:** received → checked → owners matched → files prepared → emailed → report sent, each with a time.
- **Tabs:**
  - *Summary* (counts, changes vs last week);
  - *Groups* (who got what, open the email, download the file);
  - *Not routed* (held rows with the reason, and `Decide` links);
  - *Sheet problems* (column mismatches, duplicates);
  - *Files*.
- **Stopped runs:** the stop panel (F2) replaces the timeline at the top.

### 7.3 Decisions

**Purpose:** J2, fast and confident.

```
┌ Decisions ────────────────────────── [All 22] [High 14] [Needs correction 5] [Merges 1] [Rules 2] ┐
│ ┌─────────────────────────────────────────────────────────────────────────────────────────────┐ │
│ │ HIGH 0.90                                                       row 19 · 28 Nov sheet       │ │
│ │ DEV-INF-018 · Server · Development · OpenSSH 8.9p1 · Critical                               │ │
│ │                                                                                             │ │
│ │ Sheet says   Endpoint Engineering · Bader Hamad · khalid.mansour(at)example  ✗ invalid email │ │
│ │ Suggestion   Endpoint Engineering · Bader Hamad · bader.hamad@example.com                   │ │
│ │ Because      Bader Hamad uses this address on 41 other findings                             │ │
│ │                                                                                             │ │
│ │ [Approve  A]   Reject  R   Correct  C                                                       │ │
│ └─────────────────────────────────────────────────────────────────────────────────────────────┘ │
│  Approve all 14 high-confidence guesses…                                                         │
└──────────────────────────────────────────────────────────────────────────────────────────────────┘
```

**Rules:**
- **Show the difference.** Changed fields are emphasised against the sheet's value.
- **Correct opens inline** with group and owner pickers (from known people) and a validated email.
- **Merges** ("Network Ops" → "Network Operations") show how many rows each name has.
- **Rules** show the pattern, the examples that support it and how many servers it would affect.
- **History tab:** past decisions with *Mark misrouted* / *Confirm*, plus the accuracy summary ("High-confidence guesses were right 96% of the time").

### 7.4 Groups list and group page

- **List:** the same board as Today, with all columns, search and filters (*Not replied*, *Has overdue critical*, *Bounced*).
- **Group page:**
  - **Header:** name, owners (names and emails), and email state with *Next reminder*.
  - **Actions:** `Send reminder now`, `Mark as replied`, `Copy emails`.
  - **Email timeline:** sent → reminder → reply, each openable.
  - **Findings table:** severity first, overdue flagged in words, filter chips (*Overdue · Critical · No ticket · External*).
  - **Trend:** this group's open findings over 12 weeks.

### 7.5 Add a sheet

- **A drop zone plus a file picker**, with one sentence: "Or save it in the inbox folder and vmtool picks it up within a minute."
- **Before running, a preview check:** "2,000 rows · 6 groups · 39 rows need owners · ⚠ much bigger than last week". The user chooses `Run` or `Cancel`, so most stops are prevented up front.
- **A choice:** *Email groups* (default) or *Prepare files only*.

### 7.6 Reports

See F7. Every chart has its numbers in a table underneath, for print and for screen readers.

### 7.7 Settings

Grouped as plain questions:

| Question | Contents |
|---|---|
| **How does vmtool send?** | Mode (test/live, the checklist from F5); sending mailbox; CC to the VM team |
| **When does it remind?** | After N working days; maximum reminders; working days; time of day |
| **Who can sign in?** | Users, add/disable, reset password |
| **Where are sheets dropped?** | Inbox folder path, with an `Open folder` button |
| **How are owners guessed?** | Approval mode vs auto-apply high confidence; local AI on/off |

Every setting shows its current value and a one-line effect.

### 7.8 Sign in

Username, password, `Sign in`. The error is "Wrong username or password." After 5 tries: "Too many attempts. Try again in 5 minutes." No other content.

---

## 8. Patterns and components

Use the design system's components. These new patterns are needed (add them to the design system):

| Pattern | Use | Behaviour |
|---|---|---|
| **Needs-you list** | Top of Today | Each row: count + plain sentence + one action. Sorted by urgency. Empty state is one calm line |
| **Run card** | Today, Runs | Steps with ticks while running; summary when done; red panel when stopped |
| **Mode chip** | Header | Amber TEST / teal LIVE; opens the mode settings |
| **Group status board** | Today, Groups | One row per group; email state badge + "next" column; urgency sort |
| **In-page confirm** | Any action that sends email or reruns | Expands under the button: what will happen, to whom, `Confirm` / `Cancel`. Never a browser pop-up |
| **Result line** | After an action | Replaces the action area for a few seconds; says what happened and what happens next; links to undo where possible |
| **Evidence row** | Decisions | "Sheet says / Suggestion / Because", with changed values emphasised |
| **Freshness stamp** | Page headers | "Sheet of 28 Nov · checked 4 minutes ago" |

**Interaction notes:**
- **Small local scripts are allowed** (keyboard shortcuts, bulk select, inline correct form, run progress). They are served from the tool itself, so they work offline. Every page must still work without them.
- **Run progress refreshes every few seconds** while a run is in progress, then stops.

---

## 9. Words

Use these words in the interface, emails and messages. The internal term appears in the interface only in Settings or technical details.

| Say | Not | Meaning |
|---|---|---|
| **Weekly sheet** / **sheet** | master sheet, input | The Excel file the VM team receives |
| **Run** | cycle | One processed sheet and everything done with it |
| **Group** | support group (OK in full sentences) | A team that receives findings |
| **Owner** | assignee | The person in a group responsible for a server |
| **Finding** | row, vulnerability record | One vulnerability on one server |
| **Not routed** / **held** | held row | A finding that couldn't be sent because owner or group is unknown |
| **Owner guess** / **decision** | suggestion, tier 2/3, inference | vmtool's proposal for a missing owner |
| **Test mode** / **Live** | dry run | Drafts only vs real sending |
| **Stopped** | hard stop, anomaly | A run that sent nothing because something looked wrong |
| **Reminder** | follow-up, escalation | The in-thread email after N working days |
| **Rule** | pattern rule | "Servers named `*-SEC-*` belong to Cybersecurity Operations" |

**How the copy reads:**
- **Sentence case, numbers always real** ("22 owner guesses", never "some").
- **Buttons are verbs that say the outcome:** `Send reminder to Database Operations`, `Run it`, `Approve`.
- **Messages give what happened, then what happens next:** "Approved. Goes out next week with Database Operations' email."
- **Errors give the cause and the fix:** "The 'Owner mail' column is missing. The sheet needs these columns: … `Upload a different file`".
- **No jargon, no exclamation marks, no emoji, no blame.**

---

## 10. States

Every screen designs these states:

| State | Treatment |
|---|---|
| **Healthy / nothing to do** | One calm line, small; no celebration graphics |
| **Needs attention** | A needs-you item with an action |
| **In progress** | A run card with steps; numbers marked "updating" |
| **Stopped / error** | A red panel: what happened, what it means, the fix button |
| **Empty (first use)** | Explains the next step and where to drop the sheet |
| **Stale** | If vmtool hasn't checked the inbox or replies for longer than expected, a header warning: "vmtool may be stopped — last check 3 hours ago · `How to restart`" |
| **Test mode** | Amber chip on every screen; email-related buttons say "(draft)" |
| **No permission / signed out** | Straight to sign-in, then back to the page |

---

## 11. Accessibility and layout

- **Contrast:** 4.5:1 text and 3:1 marks in light and dark (the design system tokens already meet this).
- **Keyboard and focus:** everything works with the keyboard; a visible focus ring; shortcuts listed under `?`.
- **Meaning is never colour alone:** every state has a word; severity has a word next to its swatch.
- **Screen sizes:** designed for 1366–1920px; tables scroll inside their own box below 900px; usable at 400px for a quick check on a phone over the LAN.
- **Print:** Reports and Run detail print cleanly; navigation hides when printing.

---

## 12. What changes from today's interface

| Today | New design | Why |
|---|---|---|
| Overview: 9 tiles, many charts, then the group table | **Today:** a "Needs you" list first, the run card, at most 5 tiles, the group board; charts move to Reports | J1 needs exceptions, not every number |
| "Cycles" | **Runs**, with a step timeline and tabs | Plain word; shows what happened in order |
| Review page with all cards and forms open | **Decisions:** filters, keyboard review, bulk approve with preview, result line after each action | J2 speed and confidence |
| Group page reached only from the table | **Groups** section with search, filters, reminder and replied actions | J3 and J6 |
| Run now: upload, then maybe a stop | **Add a sheet** with a pre-run preview that warns before running | Prevents most stops |
| Banner for test mode | **Mode chip** in the header, plus a guided go-live checklist | J7 safety, always visible |
| Settings: read-only config dump | **Settings** as plain questions with current values and effects | Understandable without the config file |
| No reporting view | **Reports**, printable, for managers | J5 |
| No health signal in the UI | **Stale warning** in the header when the tool stopped checking | Trust that automation is running |

---

## 13. Open questions

1. **Group access:** should support groups ever see their own page (read-only)? This affects sign-in and navigation.
2. **Live sending:** should the next run send automatically, or should someone press **Send** once per week even in live mode?
3. **Mark as replied** for answers by phone or Teams: needed?
4. **Reports:** which three numbers does your manager care about most? They lead the Reports page.
5. **Bulk approve:** allow it for high confidence only, or for any filter?
