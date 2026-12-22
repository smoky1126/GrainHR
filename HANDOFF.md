# GrainHR handoff

Current code version: **1.11.20** (`VERSION`, git tag `v1.11.20`).
GitHub: `https://github.com/smoky1126/GrainHR` branch `main`.
The next agent should clone that repo. This file is the map. `CHANGELOG.md` stops at 1.6.32, so use `git log` and `VERSION` for anything newer.

GrainHR is a Streamlit payroll and attendance app for one Hong Kong company with several shops, a central kitchen, a second company, and an office. Staff punch in on the DAKA Android app. Rosters live in Google Sheets. Pay is calculated per month, reviewed by a person, then printed as PDF salary slips.

## What is on GitHub

The application code is on GitHub. A clone is enough to read the program, run the demo, and run the tests.

Tracked and useful:

- `app/` Streamlit screens, views, sign-in, theme.
- `payroll/` calculation, attendance, staff, documents, ingest.
- `tests/` demo-data tests. Two private test files are gitignored (below).
- `deploy/` server install, update, backup, Cloudflare notes.
- `daka_robot/` the punch-export robot. `steps.example.json` is the sample. `steps.json` is not committed.
- `google/copy_rosters.gs` the Apps Script that copies roster sheets to Excel.
- `tools/test.ps1`, `tools/release.ps1`, `tools/check_private.py`.
- `company.example.toml` fake shops and fake user. Copy it to `company.toml`.
- `README.md`, `requirements.txt`, `pyproject.toml`, `薪酬系統.bat`, `示範.bat`, `local.bat.example`.

## What is not on GitHub

Cloning does not give the live company. These are gitignored on purpose. Do not commit them.

| Left out | Why |
|---|---|
| `company.toml` | Real shops, folders, Google emails, roles, privacy words. |
| `local.bat` | This PC's `PAYROLL_HOME`. |
| `data/`, `months/`, `demo/`, `daka_inbox/`, `Oct_2026/`, `templates/` | Live and sample payroll files. |
| `*.xlsx`, `*.csv`, `*.pdf`, `*.docx`, images | Pay tables, punches, slips, logo. |
| `*.json` except `daka_robot/steps.example.json` | Robot calibration (`steps.json`) and status files. |
| `.streamlit/secrets.toml`, `rclone.conf`, `.env` | OAuth, cookies, Drive credentials. |
| `tests/test_books.py`, `tests/test_october.py` | Compare real October files. Local only. Never `git add` them. |
| `logs/`, `_packages/`, `_tmp/`, `app/assets/` | Runtime and the logo. |

`tools/check_private.py` blocks a commit if a staged file contains a word listed under `[privacy]` in the local `company.toml`. Tests must use made-up names (the suite uses 陳大文, 陳大錫, Shop A). Do not put real staff names, salaries, or bank details in code, tests, or this file.

This chat is not on GitHub. The rules below are the ones already implemented in 1.6.174.

## Three copies of the program

Do not edit the shared-drive copy and expect that to be the source.

1. **Git repo (edit here).** `C:\Users\smoky1\code\GrainHR`. Commit and push only from this folder.
2. **Shared-drive release.** `tools/release.ps1` copies a tagged version to the payroll folder on the shared drive. That folder holds the running data (`data/`, `months/`) beside a released `app/`. It is not the git checkout.
3. **Server.** Ubuntu VM. Code is installed from a tag by `deploy/update.sh`. Company files stay on the rclone-mounted shared drive. The website has no public port; Cloudflare Tunnel and Cloudflare Access sit in front.

Python on the developer PC is `%LOCALAPPDATA%\GrainHR\runtime\python\python.exe`. The server uses `$GRAINHR_ROOT/.venv` (the operator's root is `/home/andrew/GrainHR`).

## How to work

```
powershell -NoProfile -ExecutionPolicy Bypass -File tools\test.ps1
```

That runs every `tests/test_*.py` except `test_october.py`, `test_app.py`, and `test_books.py`. Each file gets an empty database under `_tmp/test-data`. Real staff files are not used. The script prints `Tests passed.`

Release, only after a clean commit:

```
powershell -NoProfile -ExecutionPolicy Bypass -File tools\release.ps1 -Destination "<shared-drive GrainHR folder>"
git push origin HEAD
git push origin v<VERSION>
```

`release.ps1` refuses a dirty tree, runs a shorter test list, tags `v<VERSION>`, and copies the app onto the shared drive. The server does not follow `main`. It installs the tag:

```
curl -fsSL -o /tmp/update.sh https://raw.githubusercontent.com/smoky1126/GrainHR/v1.6.174/deploy/update.sh
GRAINHR_REF=v1.6.174 GRAINHR_ROOT=/home/andrew/GrainHR bash /tmp/update.sh
```

`update.sh` does not update the DAKA robot. After a `daka_robot/robot.py` change, copy that file onto the robot computer (`~/daka-robot/robot.py`) separately.

`app/pages/` must not exist. Streamlit would replace the Chinese menu with file names. `update.sh` deletes that folder if it appears. Screens live in `app/screens/` and are registered in `app/main.py`.

## Repo map

```
app/main.py              menu and sign-in gate
app/auth.py              Cloudflare Access, or Streamlit Google, or Windows user
app/access.py            role helpers for the UI
app/access_token.py      reads the Access JWT email
app/context.py           month picker and draft loading
app/lock.py              one person edits a month at a time
app/presence.py          "who is here" sidebar, 60 second heartbeat
app/screens/*.py         thin page entry points
app/views/*.py           the real pages
payroll/core/            config, money, settings, holidays, labels, access
payroll/pay/             monthly pay, review save, early pay, part-time
payroll/attendance/      roster, DAKA days, lateness, today
payroll/staff/           staff SQLite, directory, leave, rest-day carry
payroll/documents/       PDF slips, breakdown, autopay CSV, allowance summary
payroll/ingest/          background worker and grainhr.db
payroll/daka/            inbox merge
daka_robot/robot.py      Android UI automation that exports DAKA
```

Books, from `company.example.toml` (the real labels are only in `company.toml`):

- `bg` first company, full-time production and retail.
- `md` second company.
- `admin` office.
- Part-time books are separate (`payroll/pay/part_time.py`).

Staff groups in the example file: office `A`, production `B`, retail `R`, part-time, contract `ESL`, second company `P`.

## Login and roles

There is no password table inside GrainHR.

- **Website** (`GRAINHR_SERVER=1`): Cloudflare Access signs the person in with a company Google account. GrainHR trusts that email (`app/access_token.py`). An email missing from `[users]` in `company.toml` sees 沒有權限.
- **Optional Streamlit Google button:** only if `.streamlit/secrets.toml` has `[auth]`. That file is not committed. See `deploy/README.md`.
- **This PC, no secrets file:** the Windows user name is used. With `private = false` and no matching `[users]` row, the role becomes admin so local development works. On the server, an unknown email becomes `none`.

Roles (`payroll/core/settings.py`):

- `admin` sees every book, including office salary, MPF, and bank fields.
- `hr` (and the old name `viewer`) sees attendance and leave for office people, but not office pay. `payroll/core/access.py` blanks salary, net, MPF, and bank fields, and hides office slip files.
- Office pay files (`pay_table_admin.xlsx`, office slip folders, the accounting folder) must also be locked on Drive. Hiding them in the app is not enough if HR can open the files.

A month can be claimed by one editor (`app/lock.py`). Taking over a month is written to the log. If `GRAINHR_ALERT_TO` is set and `sendmail` exists, that address is emailed.

## Screens and the monthly workflow

Menu is built in `app/main.py` (7 self-explanatory pages across 3 groups).

| Page | File | What it is for |
|---|---|---|
| 今日出勤 | `app/views/today.py` | Daily board: who should be in, who punched, lunch alerts, unified lookup. |
| 總覽 | `app/views/overview.py` | Monthly command center: workflow progress, cost breakdown, per-book status. |
| 出勤紀錄 | `app/views/attendance.py`, `names.py` | Daily attendance grid (with inline lunch duration), lateness summary, period lunch log (non-office), and inline fuzzy name matching. |
| 審核 | `app/views/review.py`, `review_cards.py` | Priority-triaged FT exceptions and PT punch verification. |
| 薪金表 | `app/views/salary.py`, `salary_editor.py` | FT & PT pay editors (with automatic PT month-to-month rate/scheme carryover) and new joiners. |
| 出糧 | `app/views/payout.py`, `early_pay.py`, `empf.py`, `records.py` | FT/PT PDF slips & ZIP, HSBC autopay CSVs, early leaver pay, eMPF (v1.5.1 + in-app overrides), archives, and Admin month close. |
| 員工總表 | `app/views/staff.py`, `leave.py` | Staff master (join/leave/salary/renew/backups) and integrated leave balances tab. |
| 設定 | `app/views/settings_page.py` | Sync/rebuild controls, configurable `[rules]` & PT daily caps, and Admin month-lock management. |

Month flow:

1. The robot exports DAKA. Files land in `daka_inbox` and are merged into `months/YYYY_MM/daka.csv`.
2. The ingest worker (`payroll/ingest/worker.py`, timer `grainhr-ingest`) reads rosters, punches, the pay table, and leave. It writes SQLite frames. Pages read those frames. They do not rebuild the month on every click.
3. 出勤紀錄: confirm the grid. 立即同步 DAKA asks for a fresh export. An issued month is not recalculated.
4. 名字配對: a roster name with no staff link is not paid as that person.
5. 審核: CCTV for suspicious punches, 補鐘 ticks, overtime days, absence (worked / unpaid / sick), then approve. 批准並下一位 moves to the next card.
6. 出糧: pick the pay date, 製作全部糧單. PDF slips. A leaver can be paid before month end from the same page; the month-end run does not pay them again.
7. Issued months show 已出糧 in the sidebar. `history.issued_through` in `company.toml` marks the last closed month.

CCTV (`app/views/cctv.py`): a very late first punch, or a missing punch, is often the lunch punch rather than the real arrival. HR types the real minutes, ticks 不確定, ticks 照打卡, or ticks 補鐘. `0` means on time. Empty means not looked at yet. `c` stored in `cctv_late` / `cctv_early` means 補鐘. `?` means unsure: no deduction and nothing on the slip.

## Where the data lives

SQLite is not kept on the shared drive. Drive mounts do not lock SQLite safely.

- **staff.db** (`payroll/staff/store.py`). Windows default: `%LOCALAPPDATA%\GrainHR\staff.db`. Linux: `~/.local/share/grainhr/staff.db`. Override with `GRAINHR_DB`. A daily snapshot is copied to `data/staff_db_backups/`.
- **grainhr.db** (`payroll/ingest/store.py`), beside `staff.db`. Override with `GRAINHR_DATA`. Holds punches, pickled page frames (`draft`, `days`, `facts`, `sheet`, `carry`), and the 審核 adjustment lines.
- **Payroll files** under `PAYROLL_HOME` (`payroll/core/config.py` `home()`). `months/YYYY_MM/daka.csv`, `months/YYYY_MM/_system/` (adjustments, roster copies), and the slip PDFs in the month folder. `local.bat` sets `PAYROLL_HOME` on this PC. The server path comes from `[server]` `windows_root` / `linux_root` in `company.toml`.
- **Rosters.** Google Sheets are copied by `google/copy_rosters.gs` into the roster inbox. The Linux server reads `data/roster_inbox`, not the live Google Sheets.
- **Pay tables** are Excel files, one per book, named from `payroll/staff/staff.py` (`pay_table_admin.xlsx` and the shop books).

If a script on this PC reads a server backup, set both `GRAINHR_DATA` and `GRAINHR_DB` to those backup files. `load_staff()` otherwise opens this PC's own `staff.db`, which can be an old staff list. Also set `GRAINHR_NO_INGEST=1` so the script does not start a Drive sync.

Frame kinds written by the worker, keyed by month and book: `draft` (one row per person, the pay result), `days` (one row per person per day), `facts` (roster attendance), `sheet`. Adjustments (the 審核 ticks) are JSON rows in `adjustment_lines`, not only columns on the draft.

## Attendance and DAKA

`payroll/attendance/days.py` turns a roster cell plus DAKA punches into a day: late minutes, early minutes, overtime hours, missing punch, wrong site, rest day, leave.

Overtime is time outside the roster shift on a worked day. Each overtime day can be refused in 審核 (`ot_refused`). A refused day is not paid, not printed, and cannot be used as 補鐘. Office staff (`book == admin`) never get overtime pay (`no_overtime` in the pay build).

A person who is on the roster but missing from the DAKA export still shows the roster shift on 出勤紀錄, with status `DAKA 沒有此人`. That day is not treated as a normal punched day. The usual cause is the robot's DAKA app holding an old staff list. `robot.py` force-stops `com.dakaclock.dakaclock` before each export so the app reloads users. The robot computer must be running that copy of `robot.py`. If the export is still missing a current employee, sign the robot's DAKA app out and back in. The password is never stored in the repo.

Four punches in a day (in, lunch out, lunch in, out) is the normal shop pattern. Three punches often means the morning clock-in was skipped. A lateness of several hours is usually that missed morning punch, not a real arrival after lunch. CCTV is how HR decides.

`PAY_DEDUCT_MINUTES` is 10 (`payroll/core/money.py`). Under 10 minutes, late or early, is not deducted and not printed. 10 or more is deducted in full. The attendance bonus is a different rule: late by 5 minutes or less still qualifies (`LATE_GRACE_MINUTES`).

## 補鐘 (covering with overtime)

This is the rule in 1.6.174. A 1.6.169 experiment covered early leave only. That was reverted. Late and early leave both count.

- On 審核, a day ticked 補鐘 (`c`) is paid for by this month's overtime. Earliest day first. On the same day, lateness is spent before early leave.
- The old month-level choice `time_choice = cover` still spends the same way (`extra_late` in `cover_outcome`).
- Overtime left after 補鐘 can be paid only if 審核 chooses 支薪 (`ot_choice`). A leaver is paid the leftover unless it was saved as time off. Blank choice on a normal month pays nothing.
- If 補鐘 minutes exceed overtime, the uncovered remainder is deducted. A remainder under 10 minutes is waived. The shortfall is reported on the review card and, when it is 10 minutes or more, on the slip as 照扣.
- The slip shows an Overtime line when overtime pay is not zero, or when some overtime was spent on 補鐘. Unpaid overtime with no 補鐘 stays off the slip.
- The first overtime line is `OT (Hours): gross – spent = left`, rounded to two decimals, the same rounding as `Total 補鐘 (hrs)`.
- Deduction block: `Total 補鐘 (hrs)`, then one line per ticked day with the punch and the roster time. The words 遲到 and 早退 are not used on those lines. A day that is 補鐘 is not also listed as ordinary lateness.
- Code: `cover_items`, `spend_overtime`, `cover_outcome` in `payroll/pay/payroll.py`. The slip repeats the same function in `payroll/documents/slip_pdf.py` `_cover_outcome`, so the PDF matches the pay figure.

## Pay rules (as coded)

Constants live in `payroll/core/config.py` and `payroll/core/money.py`.

- Hour divisor **9.5** (`HOUR_STANDARD`). Overtime pay and lateness deduction both use monthly salary ÷ days in the month ÷ 9.5. A minute is that hour ÷ 60.
- **MPF** 5% of relevant income, only for scheme `mpf`. No MPF under 7,100. Income above 30,000 is capped. Employer contribution matches the employee figure in this code. Mainland scheme `rent` has no MPF.
- **Mainland rent** is 10% of basic salary after salary deductions. Water and electricity are separate and are not inside the 10%.
- **Attendance bonus** 1,000 for a full clean month: no lateness over 5 minutes, no early leave, no unpaid absence. It is earned every clean month and paid out in March, June, September, and December. Office, part-time, and mainland staff are not eligible. A saved override replaces the calculated amount.
- **Office:** no overtime pay and no minute deduction. A day late by 15 minutes or more (`OFFICE_SLIP_MINUTES`) is a yes/no: print it on the slip, or leave it off. It is not a salary deduction.
- **Unpaid leave** is monthly salary ÷ days in the month × days. Sick days are included when the unpaid-days cell was left blank. The slip lists the NPL dates. A day confirmed unpaid or sick does not also say the punch was missing.
- **Annual leave on a last payment:** full monthly salary × 12 ÷ 365 × unused days. Added into other income and shown as its own slip line.
- **Rest days.** Local shop and production staff get 6 rest days a month from November 2026 (`LOCAL_REST_DAYS`, `LOCAL_REST_FROM`). Mainland staff keep the number stored on the person. Office staff and owners have no rest-day bank. A month with sick leave in the previous month grants one fewer rest day. A new joiner gets floor(days worked ÷ 5) in the join month.
- **Unused rest days for a leaver** are paid from November 2026 (`REST_PAYOUT_FROM`) at the same annual-leave rate, and shown as `Unused Rest Day 未使用例假`. People whose November 2026 pay was already issued early, before this rule, are excluded so they are not paid twice. A negative rest balance is not deducted. That case was left undecided.
- **Last payment.** Full monthly basic for the month, unused annual leave, unused rest days when the rule applies, and typed final transport and health allowance. MPF on a last payment is 5% of the income column (basic, unused annual leave, overtime, attendance bonus). Transport, health allowance, and deductions are outside that 5%. Contract end (`payroll/staff/contracts.py`) stops pay on the last working day for mainland staff. A renewal date is entered on 出糧.
- **Owners / varying pay** are the names in `[people] varying_pay`. They are not on the monthly rest-day bank. Some employee numbers in `no_monthly_pay` stay on the staff list and are not paid every month. `manual_pay` entries must be typed.
- **Part-time** is a separate build (`payroll/pay/part_time.py`), not the full-time draft.
- Net pay is basic + other income + overtime − rent − unpaid − water − electricity − employee MPF + manual delta + bonus paid.

Slip layout is `payroll/documents/slip_pdf.py` `slip_content`. Payments and deductions are columns. 補鐘 and punch notes sit with the deductions. Office and shop slips use the same builder. The logo is `app/assets/logo.jpg`, which is gitignored.

## Ingest, speed, and Drive

Pages must stay fast. The worker fills `grainhr.db`. A click reads the cached frame (`cached_frame` checks a revision stamp before unpickling). `ensure()` must not block the page; the UI nudges the worker. Do not recompute old issued months on ordinary clicks.

`app/drive_health.py` checks the rclone mount on a timer and shows a banner. Pages keep working from SQLite when Drive is down. A normal click must not touch Drive.

The Drive unit is `grainhr-drive.service` (rclone, remote name `grainhr`, mount `/srv/grainhr/hr`). If the mount dies, the app fails while importing paths under the staff-record folder. Restart that service. Do not commit `rclone.conf`.

## DAKA robot

`daka_robot/robot.py` drives the real DAKA app on an emulator with uiautomator2. It taps by the labels in `steps.json` (not committed). It does not type the DAKA password. Each export cold-starts the app (`am force-stop` then `app_start`) so a days-long process does not keep a stale user list. Exports go to an outbox, then into `daka_inbox` on the server. Any new CSV in that inbox is merged. Status is written to `outbox/status.json` and the inbox `_狀態.json`.

Timers: `daka-robot.timer`, `daka-watch.timer`. Setup notes are `daka_robot/setup_server.sh` and `run_daily.sh`. The saver Android package id in the example config is `hk.example.dakasave`. The live DAKA package used by the force-stop is `com.dakaclock.dakaclock`.

## Server deploy (short)

`deploy/README.md` is the long version. In order: new rclone secret (never commit it), Ubuntu VM with SSH only, `deploy/setup_vm.sh`, user systemd for the Drive mount, Cloudflare Access in front of the tunnel to `127.0.0.1:8501`, `[users]` emails in `company.toml`, then `grainhr.service`. No HTTP firewall rule. Backups: `deploy/backup.sh` from cron, 30 days kept. `deploy/CUTOVER.md` is the old dual-running week. `deploy/add_swap.sh` was used when the VM was short of RAM (e2-medium, 4 GB, plus swap).

## Tests worth knowing

`tools/test.ps1` is the full local suite. `release.ps1` runs a shorter list. Private October comparison is `tests/test_october.py` and is never part of either.

Recent behaviour is locked in:

- `tests/test_cctv.py` — 補鐘 spends overtime on late and early; a remainder under 10 minutes is waived; CCTV marks replace punch minutes.
- `tests/test_month_slips.py` — slip lines, hidden unpaid overtime when nothing was covered, 補鐘 block when overtime was spent.
- `tests/test_days.py` — day status, including a roster shift for someone absent from DAKA.
- `tests/test_early.py` — unused rest days on a last slip from November 2026.
- `tests/test_security.py`, `tests/test_access_token.py` — role and Access email.

## Rules for the next agent

- Edit `C:\Users\smoky1\code\GrainHR`. Commit only when asked. Push only when asked. Never force-push `main`.
- Never commit `company.toml`, databases, spreadsheets, slips, `steps.json`, secrets, or `tests/test_books.py` / `tests/test_october.py`.
- Run `tools/check_private.py` on the staged files before a commit. It is also what stops a real name landing in git.
- After a pay-rule change, run `tools/test.ps1` and say `Tests passed.`
- Ship with a new `VERSION`, a tag, `release.ps1`, and `deploy/update.sh` at that tag. Regenerating slips on the server is a separate human step. Old PDFs keep the old wording until they are rebuilt.
- The robot is a second deploy. Say so when `robot.py` changes.
- Do not add a folder named `app/pages`.
- When checking live November (or any month) figures, point `GRAINHR_DB` at the staff backup and `GRAINHR_DATA` at the grainhr backup. The PC's own `%LOCALAPPDATA%\GrainHR\staff.db` is the wrong file.
