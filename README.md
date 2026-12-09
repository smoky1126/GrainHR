# GrainHR

Internal Hong Kong multi-shop HR, attendance, and payroll web application built with **Python 3.12**, **Streamlit**, **ECharts**, **fpdf2**, and **SQLite**.

## Core Capabilities
- **Daily Operations (`今日出勤`):** Real-time DAKA attendance KPIs, per-location ECharts breakdown, midday lunch-break alerts, and unified searchable roster table.
- **Monthly Payroll Workflow (`總覽` → `出勤紀錄` → `審核` → `薪金表` → `出糧`):**
  - Automated DAKA & 12-shop Google Sheets roster ingest into local SQLite (`grainhr.db`).
  - Automatic fuzzy name-matching suggestions (alerts only when unmatched names exist).
  - Priority-triaged review inbox for FT exceptions (CCTV, absence, OT pay/補鐘), PT punch verification, and alert-only lunch checks.
  - Full-time & part-time pay editors with automatic month-to-month PT rate/scheme carryover.
  - Single-pass FT/PT PDF payslips (individual + ZIP), HSBC autopay CSVs, early leaver payouts, Hong Kong eMPF Standard Contribution Upload (v1.5.1) with in-app member overrides, and Admin month-close locking.
- **People & System (`員工總表` + `設定`):** Staff master with integrated leave balances, RBAC (`admin` vs `hr`), configurable policy thresholds, and backup restore.

## Quick Start (Local)
1. Copy `company.example.toml` to `company.toml` and fill in company details (`company.toml` is gitignored).
2. Copy `local.bat.example` to `local.bat` and point `PAYROLL_HOME` to your payroll data folder.
3. Run `薪酬系統.bat` (or `示範.bat` for isolated demo mode).

## Testing & Privacy Check
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\test.ps1
python tools/check_private.py
```

## Production Deployment (Linux VM)
```bash
curl -fsSL https://raw.githubusercontent.com/smoky1126/GrainHR/main/deploy/update.sh -o /tmp/update.sh
GRAINHR_REF=vX.Y.Z bash /tmp/update.sh
```
