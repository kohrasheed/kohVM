# vmtool

You save the weekly VM master sheet into a folder. vmtool then does the rest: it splits the sheet per support group, emails each group through Outlook, sends you a run report, watches for replies, sends reminders, and keeps a dashboard up to date. It runs fully offline.

## Getting started

### Once: set it up (about 5 minutes)

1. Copy this folder to the Windows PC that has classic Outlook (with the `wheels` folder if that PC has no internet).
2. Double-click **`setup.cmd`**. It installs the tool the first time, then asks a few questions:
   - Send through Outlook? Which account?
   - Where should run reports go?
   - Test mode: drafts only, or real sending?
   - Which folder will you drop sheets into?
   - Should each support group get its own dashboard file? (Leave blank for no.)
   - What login do you want for the dashboard?
3. Say **yes** to desktop shortcuts and to starting automatically at logon.

### Every week

**Save the master sheet into the inbox folder.** Use the desktop shortcut *VM Inbox*. That's all.

vmtool picks the sheet up within a minute, emails each group, and emails you the run report. Over the following days it watches for replies and sends reminders by itself.

### When you want to check

Open the desktop shortcut *VM Dashboard*. You'll see:
- who has replied;
- overdue findings;
- each group's page;
- a link to any owner guesses waiting for your approval. These are rows where the sheet had no owner or no valid address.

### Good to know

- **Leave the PC on and stay logged on.** A locked screen is fine. Outlook only lets vmtool send from your logged-on session.
- **vmtool runs in a minimised window called `vmtool`.** Closing it stops vmtool. *Start VM tool* on the desktop starts it again.
- **It starts in test mode**, so emails are only drafts. When the drafts look right, run `setup.cmd` again and answer **no** to test mode.
- **A sheet that can't be processed** goes to the `rejected` folder next to the inbox, with a text file saying why. You also get an email alert.

---

# Reference

Everything below is detail for setting up, troubleshooting or changing behaviour. You don't need it for daily use.

`vmtool` is a working name. To rename it, change `APP_NAME` in `vmtool/__init__.py`, plus `name` and `[project.scripts]` in `pyproject.toml`.

**Commands behind the shortcuts:**
- `vmtool setup`: the questions above. Run it again to change your answers.
- `vmtool start`: runs everything (inbox, replies, reminders, dashboard) in one window.

## Status: all six phases built

- **Phase 1:** ingest, validation and hard stops, tier-1 owner resolution, consolidation, per-group split files, run report, SQLite store, CLI.
- **Phase 2:** one e-mail per group with the tracking ID in the subject, an HTML template, the group file attached, `FakeProvider` and `OutlookComProvider` (drafts and real send), an outbound queue that doubles as the audit record, the no-double-send rule, and the VM-team run report and hard-stop alert.
- **Phase 3:** a mailbox scan that matches replies by tracking ID (falling back to the Outlook conversation), records auto-replies and bounces separately, and sends reminders in the original thread after N working days, with a maximum count and an escalation CC. There is also a per-cycle tracking report, and cycles close automatically.
- **Phase 4:** a web UI with an overview dashboard, one page per support group, the cycle list and cycle detail, Run now with upload, a read-only settings page and local login.
- **Phase 5:** `vmtool watch` polls the inbox and checks that a file has stopped changing before reading it, runs reply tracking on an interval and sends reminders once per working day. It rejects bad files with the reason, reports its status in the web UI, and comes with a Windows logon-task script and Linux systemd examples.
- **Phase 6:** owner inference. Tier 2 (rules and history) and tier 3 (local LLM), a review queue in the web UI and CLI, approved decisions written to a mapping table, proposed pattern rules, a log of every suggestion with its outcome, an accuracy report, and replay.

## Owner inference (phase 6)

Rows that tier 1 holds (blank group, blank owner, or a blank or invalid owner mail) go through:

| Source | Fills | Confidence |
|---|---|---|
| `mapping`: approved past decision for this asset | group, owner, mail | 1.00, applied directly |
| `owner_email_map`: approved mail for this owner name | mail | 1.00, applied directly |
| `history`: same asset resolved in a previous cycle | group, owner, mail | 0.85–0.95 (more cycles agreeing = higher) |
| `owner_email`: same owner name has exactly one address on other rows | mail | 0.90 |
| `cmdb`: `Support group (CMDB)` column | group | 0.80 (0.60 if the group is unknown) |
| `rule`: an accepted asset-name pattern rule (e.g. `*-SEC-*`) | group (and owner) | 0.60 + 0.03 per supporting approval, max 0.90 |
| `group_owner`: the group has exactly one known owner | owner, mail | 0.70 |
| `llm` (tier 3): local model, validated against the known groups and owners | group, owner, mail | computed (below) |

A row's confidence is the lowest among the pieces that were inferred. It moves up when other sources agree on the group and down when they disagree. An incomplete suggestion is always `low`. Levels come from `resolution.threshold_high` / `threshold_medium`.

**Approval mode (default):** every suggestion waits in the **Review** page (or `vmtool review list`), and the row stays held with "pending review". Each suggestion shows the evidence: asset, type, environment, what the sheet had, why the row was held, the suggestion, the reason and the confidence. You can **Approve**, **Reject** (with an optional note), or **Correct** the group, owner and mail.
- **Approve / correct** writes the decision to the mapping table: asset → group/owner/mail, and owner → mail. The same case then resolves directly next cycle. The finding is updated in the open cycle too. If the group hasn't been mailed yet, its file is rebuilt with the row included. If it has, the finding goes out next cycle, or right away with `send --group X --force`.
- **Reject** is remembered: that group is not proposed for that asset again.
- **Group aliases** ("Network Ops" vs "Network Operations") are proposed the same way. An approved alias merges the names from the next run.
- **Pattern rules** are proposed when `rule_min_support` approvals share an asset-name pattern and known data doesn't contradict it. A person accepts or rejects them.
- **Mark misrouted / confirm** on any applied suggestion records the outcome. Misrouted also switches off the mapping it created.
- **Auto-apply:** `resolution.auto_apply_high: true` applies `high` suggestions directly. They are flagged "inferred" (resolution tier `tier2` / `tier3`) in the run report and dashboard. `low` is never applied.

**Tier 3 (local LLM):** set `resolution.tier3_enabled: true`, `llm.enabled: true`, `llm.model` and `llm.base_url` (vLLM, or Ollama's `/v1`).
- **What the model gets:** the row's asset, type, environment, software and exposure; the known groups with their owners; the most similar resolved assets; and recent human decisions.
- **What it must return:** strict JSON (it is asked for JSON-schema output, falling back to JSON mode). Anything naming a group or owner that isn't known is rejected and logged as `invalid`.
- **Confidence is computed by the tool:** `0.45 × evidence + 0.35 × model_confidence ± 0.20 for CMDB agreement`. Evidence is the share of assets with the same name pattern that belong to the suggested group.
- **The model also rates alias suggestions.**
- **Data stays local:** the client refuses hosts that don't resolve to a loopback or private address (unless listed in `llm.allow_hosts`) and ignores proxy settings.
- **Failures:** on a timeout or an unreachable server, the remaining rows are simply held and the run report says so. Every suggestion records the model and prompt version (`owner-v1`).

```powershell
vmtool review list [--cycle ID]
vmtool review approve 12 | reject 12 --note "..." | correct 12 --group "..." --owner "..." --mail "..."
vmtool review outcome 12 misrouted
vmtool review rules | rule-accept 3 | rule-reject 3
vmtool review accuracy [--cycle ID]       # per tier / source / level / model: auto, approved, corrected, rejected, approval rate
vmtool replay --cycle ID --auto-apply-high --threshold-high 0.75 [--model qwen3-27b | --no-llm]
```

**Replay** re-resolves a past cycle from its archived sheet, using only what was known then (mappings, rules and history from before it), with the settings you give. It compares the result with what happened live and with the human decisions: values changed, levels changed, how many would have been auto-applied, and how many of those matched what people decided. It writes nothing to the database, only a report under `cycles/<ID>/replay/`.

## Hands-off operation (`vmtool watch`)

Set `watcher.enabled: true`, then run `vmtool watch`. Every `watcher.poll_seconds` it:

1. **Polls the inbox** (`paths.inbox`, which can be a network share). A file is read only after its size and timestamp have stayed the same for `watcher.stable_seconds` and Excel has no `~$` owner file open for it. It is then moved into `inbox/processing/`; the move fails while another program still holds the file, so a copy in progress is never read. Then it does a full `run`:
   - **completed:** the file leaves the inbox; the exact bytes are in `archive/<cycle>/`.
   - **hard stop or error:** the file goes to `inbox/rejected/` with a `.txt` giving the reason, and the VM team gets the alert. Fix the problem and drop it again (use the CLI with `--force` / `--accept-anomaly` if the stop was expected).
   - **another run in progress:** the file goes back to the inbox and is retried later.
2. **Scans for replies** every `tracking.scan_interval_minutes`, while an open cycle has sent mail.
3. **Sends due reminders** once per working day, at or after `reminders.run_at`.

Each tick writes `data/scheduler_state.json`. The web UI shows it under **Settings › Scheduler**: running or not, last file, last scan, last reminders, last error. Only one watcher can run per data folder; a killed watcher's lock expires after about 10 minutes.

### Running it unattended on the Outlook PC

Classic Outlook can only be automated **from the logged-on user's session**. Do not install the watcher as a Windows service or as a task that runs "whether the user is logged on or not"; COM calls to Outlook fail there. Instead:

```powershell
.\deploy\windows\install-tasks.ps1 -InstallDir C:\vmtool -Config C:\vmtool\config.yaml -Web
Start-ScheduledTask -TaskName vmtool-watch
```

This registers `vmtool-watch` (and `vmtool-web` with `-Web`) to start when the sending user logs on, restart on failure, and never time out. Remove them with `-Uninstall`. Also:
- Set the power plan so the PC never sleeps.
- Leave the user logged on; a locked screen is fine.
- Outlook starts on demand if it isn't open.

### On the DGX (Linux)

`deploy/linux/vmtool-watch.service` and `vmtool-web.service` are example systemd units. In the split shape, core runs with `mail.dispatch: agent` and a database shared with the Windows PC, and the PC runs `vmtool mail-agent` to send. Reply tracking still needs the Outlook mailbox, so until a non-Outlook mail provider exists, keep `watch` on the Outlook PC. The unit files explain this.

## Web UI

```powershell
vmtool user add alice                 # create a VM-team admin (prompts for a password, min 10 chars)
vmtool web                            # http://127.0.0.1:8080/ (web.host / web.port in config)
vmtool user passwd alice | user disable alice | user list
```

Pages:
- **Overview:** the latest cycle, or pick one. Shows tiles for open, critical, overdue, no ticket, new, fixed, groups replied and held. Then e-mail state (mailed, replied, not replied, reminders, bounced addresses), open findings by severity, status, exposure, environment, ticket state, the four "Number of" totals, age (oldest, average, overdue per severity against SLA), cycle over cycle, owner resolution, a 12-cycle trend, and a table of all groups.
- **Group page:** the same figures for one group, the e-mail timeline (sent, drafts, reminders, replies, auto-replies, bounces), its trend, and its open findings with overdue rows highlighted.
- **Cycles / cycle detail:** run status and totals, hard-stop reason, anomalies, per-group send state, all messages, held rows, group-column mismatches, and downloads of every file in the cycle folder.
- **Run now:** upload a master sheet, then choose a full run or split only. It defaults to drafts; "send for real" only appears when the config has `mail.dry_run: false`. The force and accept-anomaly overrides are here too.
- **Settings:** the effective configuration (read-only) and the user list.
- **Review:** a placeholder until phase 6.

Offline by construction:
- No JavaScript and no external files. Charts are SVG drawn on the server; the CSS and icon are in `vmtool/web/static`.
- Every page is sent with `Content-Security-Policy: default-src 'self'`, so the browser refuses anything that isn't from the server itself.
- A test renders every page and fails on any external reference.

Security: passwords use scrypt (stdlib). Sessions are random tokens stored hashed in the database, in an HttpOnly, SameSite=Strict cookie. Every form carries a CSRF token, failed logins are throttled, and logins and Run-now uploads are logged in `run_events`. The default bind is `127.0.0.1`. If you set `web.host: 0.0.0.0` for the LAN, put it behind TLS and set `web.cookie_secure: true`.

`vmtool dev demo .demo` builds a demo data folder with FakeProvider mail and a `demo` login (password in `.demo/demo-login.txt`), for trying the UI.

> The schema changes between phases until migrations are added. Delete any `vmtool.db` from an earlier phase before running (it only held test data).

## Support-group dashboards

Each support group can get its own Excel dashboard showing only its own findings. vmtool writes one workbook per group:

```
<dashboard folder>/<Group name>/<Group name> - Dashboard.xlsx
```

The workbook has tiles (open, critical, overdue, no ticket, new, fixed), the group's e-mail status, charts, an "overdue first" list and a filterable Findings sheet. It holds what the group is e-mailed: open findings with a resolved owner. Rows still waiting for an owner are left out until you approve them, so a group's total can be lower than on your own dashboard.

**Turn it on**

1. In SharePoint, create a document library for the dashboards and use **Sync** so it appears as a folder on this PC. A network share works too. Check your data policy first: this puts vulnerability data on that service, which is outside vmtool's offline boundary.
2. Run `setup.cmd` (or `vmtool setup`) and give that folder when asked for the group dashboards folder.
3. Run `vmtool portal` once to create the files from the latest run.
4. Give each group access to **its own folder only**. vmtool does not set permissions. `data/portal_access.csv` lists each folder with its owners' addresses; it is kept outside the shared folder. On SharePoint, break permission inheritance on each group folder, and don't give groups access to the library itself.

After that the files update by themselves: after each run or send, when a group's reply or reminder status changes, and when you approve an owner. File names stay the same, so links keep working. If someone has a file open and it can't be replaced, the run still completes, the failure is reported, and `vmtool portal` retries.

```powershell
vmtool portal                         # rewrite all group dashboards for the latest run
vmtool portal -g WINST                # one group
```

Timing on this project's test PC: a few seconds for 2,000 rows in 6 groups; about 2 minutes for 200,000 rows in 6 groups (about 30 seconds to rewrite one group). The Findings sheet is capped at `portal.max_findings` rows (100,000), most urgent first. Power BI is not needed.

## Setup on the Windows PC (offline)

On a machine **with** internet, using the same Python minor version and architecture as the target:

```powershell
pip download -r requirements-dev.txt -d wheels --only-binary=:all: --platform win_amd64 --python-version 3.12
```

Copy the repository and the `wheels` folder to the target PC, then:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\pip install --no-index --find-links wheels -r requirements-dev.txt
.\.venv\Scripts\pip install --no-index --find-links wheels --no-build-isolation -e .
copy config.example.yaml config.yaml
.\.venv\Scripts\vmtool version
```

For the DGX (Linux), download the wheels again with `--platform manylinux2014_x86_64` (or `aarch64`, depending on the DGX model). Everything in phase 1 is platform-neutral.

On the Outlook PC, also install `pywin32` (`requirements-windows.txt`; add it to the `pip download` step).

### Outlook PC checklist

1. Install **classic** Outlook ("new Outlook" has no COM interface) and sign in as the sending account. If you send from a shared VM mailbox, you need Send As or Send on Behalf rights on it.
2. In `config.yaml`, set `mail.provider: outlook`, `mail.sending_account` (and `send_on_behalf_of` for a shared mailbox), `cc`, and `vm_team_alert`.
3. Run with `dry_run: true` first. Outlook should get one draft per group in the Drafts folder. Check the recipients, subject, body and attachment.
4. For a first real send, set `dry_run: false` and `test_redirect: <your address>`, then send to one group: `vmtool send -g <CODE>`. Every copy comes to you, with a banner listing the intended recipients.
5. Remove `test_redirect`, and send for real.
6. Phase 3 check: reply to the test e-mail from another account, then run `vmtool track`. The group should show `replied`. An out-of-office reply should show as an auto-reply, and the group stays `sent`. To check a reminder without waiting a week, temporarily set `reminders.after_working_days: 0` and run `vmtool remind`. The reminder should appear in the same Outlook conversation.

If Outlook shows "A program is trying to send e-mail" prompts, IT has to allow programmatic access with the Trust Center / Group Policy setting (spec open item 10). Usually up-to-date antivirus that Outlook recognizes is enough.

## Usage

```powershell
vmtool validate master.xlsx           # read-only check: counts, held rows, hard stops
vmtool split master.xlsx              # opens a cycle, writes group files and the report, no mail
vmtool run master.xlsx                # split + one e-mail per group + run report to the VM team
vmtool run master.xlsx -g WINST       # only one group (name, code or folder name)
vmtool send -g WINST                  # e-mail groups of the latest cycle (after checking drafts)
vmtool send --cycle 20261128-01 --force   # mail again groups already mailed this cycle
vmtool mail-agent [--once]            # process queued mail (split deployment, on the Outlook PC)
vmtool track                          # scan the mailbox; show each group's reply state
vmtool remind [--dry-run]             # scan, then send due reminders in-thread
vmtool close --cycle 20261128-01      # stop tracking a cycle by hand
vmtool status                         # recent cycles
vmtool status --cycle 20261128-01     # one cycle's summary and its messages as JSON
vmtool portal                         # rewrite the support-group dashboards
vmtool config                         # effective configuration
```

**Dry-run vs real send:** `mail.dry_run: true` (the default) creates drafts only. `--dry-run` forces drafts. `--no-dry-run` is refused unless the config says `dry_run: false`, so real sending is always a deliberate config change.

**No double send:** a group gets at most one e-mail per cycle. Drafts don't count, so you can check the drafts and then `send` for real. A message that failed can be retried. Sending again after a real send needs `--force`, and the message is recorded as forced. A file that already caused mail to be sent can't start a new cycle without `--force`, even if its run crashed.

**Recipients** come only from the sheet (`Owner mail` of that group's e-mailed rows, plus `Support group mail` if that column exists) and from config (`cc`, `bcc`, `vm_team_alert`, `test_redirect`). `allowed_domains` drops anything else and reports it.

**Audit:** every message is a row in `outbound_messages`: recipients before and after filters, subject, tracking ID, attachment path and SHA-256, provider ID, Outlook ConversationID, status and error. Each step is also in `run_events`. Before sending, the attachment hash is checked again, and a file that changed is not sent.

**Hard stops** send nothing to groups. They create an alert to `vm_team_alert` (a draft while in dry run). `split` never sends mail, including alerts.

**Tracking:** `track` scans the Inbox newest-first back to the earliest send of the open cycles. That is the Inbox of `tracking.mailbox` if set, otherwise of the sending account. A message belongs to a group when its subject contains the group's tracking ID, or (if the subject was edited) when it sits in the same Outlook conversation. Each message is then classified:
- **Bounce:** NDR message class, delivery-status report, mailer-daemon or postmaster sender, or an "Undeliverable"-type subject. The bounced addresses are taken from the report, and only addresses we actually mailed are kept.
- **Auto-reply:** out-of-office or rule template, `Auto-Submitted` / `X-Autoreply` / `Precedence` headers, read receipts, or "Automatic reply"-type subjects in several languages.
- **Reply:** anything else.

Mail from the VM team itself (sending account, cc, bcc, alert addresses, `tracking.ignore_senders`) never counts as a reply. Reply text is never read or stored. Only cycles with status `completed` are tracked: a cycle closes when the next one completes, or with `close`. Dry-run drafts are not tracked, because nothing was sent. Each scan rewrites `cycles/<cycle>/tracking.html|xlsx`.

**Reminders:** `remind` scans first, so a reply that just arrived stops its reminder. Then, for each sent group with no reply, it sends a reminder once `reminders.after_working_days` working days (`schedule.working_days`, Sun–Thu by default) have passed since the last e-mail. The reminder is a Reply All on the original in Sent Items, so it lands in the same thread with the same tracking ID. Recipients are always set explicitly to the original recipients minus bounced addresses, plus `escalation_cc` from the configured reminder number on. It stops after `max_reminders`. The dry-run rules match the initial e-mail: drafts don't count as reminders sent, and the same draft is never created twice.

**Template:** `vmtool/templates/group_email.html.j2` (initial e-mail) and `reminder_email.html.j2` (reminder). Copy it into `mail.template_dir` to change the wording; the variables are listed in `vmtool/core/outbound.py:group_context`.

Options: `--force` processes a file that was already processed. `--accept-anomaly` continues after a large change in row or group count. `-c/--config` sets the config path; the default is `$VMTOOL_CONFIG`, then `./config.yaml`, then built-in defaults.

Exit codes: `0` success, `1` error, `2` hard stop (nothing sent), `3` another run in progress.

### Output

```
data/
  archive/<cycle>/<original file>          exact bytes that were processed
  cycles/<cycle>/run_report.xlsx|.html
  cycles/<cycle>/held_rows.xlsx            original columns + source row + reason
  cycles/<cycle>/groups/<slug>/<slug>_<cycle>.xlsx
  cycles/<cycle>/groups/<slug>/email.html  rendered body, as sent
  outbox/drafts|sent/*.eml                 FakeProvider only
  logs/vmtool.log                          no finding rows are logged
  vmtool.db
```

Every attempt gets a cycle ID, including hard stops, so each one leaves a report. Duplicate-file and anomaly checks only compare against *completed* cycles.

## Rules implemented (phase 1)

- **Hard stops:** unreadable file, missing or duplicated required headers, empty sheet, file hash already processed, row or group count change > 50% versus the last completed cycle (skipped on the first cycle), held rows > 30%.
- **Held rows:** blank support group, blank owner, blank or invalid owner mail. Held rows go in `held_rows.xlsx` and are never written to group files.
- **Exact duplicate rows** (all values equal except `#`) are dropped and listed.
- **Group names** are merged when they differ only in case or spacing. Likely variants such as "Network Ops" and "Network Operations" are **reported, not merged**. Merging them is an alias decision for phase 6.
- **Mismatches** between `Support group` and `Support group (CMDB)` are listed in the report.
- **Group files** contain open statuses only (`New`, `In Progress`), keep all source columns in their original order, and are sorted by severity, then Worst QDS descending. The header is frozen and has filters.
- **Group code and folder** are assigned the first time a group is seen, stored in the database, and never change.
- **Cycle comparison:** new, carried over, and fixed (open last cycle, and now absent or `Resolved`).

## Tests

```powershell
.\.venv\Scripts\python -m pytest
```

Fixtures are generated in code (`vmtool/devtools/synthetic.py`). `vmtool dev make-fixtures tests/fixtures` also writes them as files for manual runs: a 7-row sample, a 400-row messy sheet, and a follow-up week's sheet. Put the real `VM_master_sample.xlsx` in `tests/fixtures/` to turn on the real-sample test.
