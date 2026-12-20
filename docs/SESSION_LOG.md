# Agentic RAG — Full Session Progress Log

> [!NOTE]
> **Historical record (2026-09-28).** This log describes the project as it was on that date. Several items were changed later: the OTP verification flow and its endpoints were removed (the `otp_codes` table remains but is unused), email now goes through SMTP first with Resend as fallback, and the code moved into `backend/` and `frontend/`. For the current system see [README](../README.md), [TRD](TRD.md) and [HANDOFF](HANDOFF.md).
**Date**: 2026-09-28  
**Project**: Agentic RAG Platform

---

## What We Did (In Order)

---

### 1. Understood the Current Storage Setup
- Project was using **SQLite** (`data/app.db`) via `db.py`
- SQLite stores: `users`, `conversations`, `messages`
- Everything was saving fine locally, but not production-grade

---

### 2. Connected Supabase PostgreSQL

**Why**: SQLite is single-file and not suitable for multi-user/cloud production.

**Steps taken**:
1. Signed up at [supabase.com](https://supabase.com)
2. Created a new project: **Agentic-Rag**
3. Clicked **Connect → Direct Connection** to get the connection string
4. Hit issue: password contained `@` symbol → broke the URL
5. Switched to **Session Pooler** URL (more reliable, works without IPv6)
6. Pasted the URL into `.env`:
   ```
   DATABASE_URL=postgresql://postgres.xxxx:password@aws-0-xx.pooler.supabase.com:5432/postgres
   ```
7. Installed PostgreSQL Python driver:
   ```
   pip install psycopg2-binary
   ```

**Files changed**:
- `db.py` — completely rewritten to support both PostgreSQL and SQLite automatically based on whether `DATABASE_URL` is set

**Tables created in Supabase**:
- `users`, `conversations`, `messages`

---

### 3. Fixed `.env` Parse Warning
- A comment in `.env` was broken across two lines causing `python-dotenv could not parse statement at line 21`
- Fixed by joining the broken comment into one line

---

### 4. Installed Resend for Transactional Email

**Why**: Needed a way to send OTP verification codes and confirmation emails.

**Steps taken**:
1. Signed up at [resend.com](https://resend.com)
2. Got API key
3. Installed SDK: `pip install resend`
4. Added to `.env`:
   ```
   RESEND_API_KEY=re_xxxxxxxxxxxx
   EMAIL_FROM=NexusTech <no-reply@example.com>
   OTP_EXPIRE_MINUTES=10
   ```

**Files created**:
- `email_service.py` — handles all email sending (OTP + confirmation), branded HTML templates, graceful fallback to logging if key missing

---

### 5. Added OTP Verification System

**Why**: To verify visitors actually own the email they submit in the lead gate.

**Backend changes** (`db.py`):
- Added `otp_codes` table
- Added `save_otp()`, `verify_otp()`, `cleanup_expired_otps()` functions

**Backend changes** (`app.py`):
- `POST /api/public/otp/send` — generates 6-digit OTP, saves to DB, emails it
- `POST /api/public/otp/verify` — checks the submitted code against DB

**Frontend changes** (`LeadGate.tsx`):
- Rewritten as a 2-step flow
- Step 1: Name, Email, Company → sends OTP
- Step 2: User enters 6-digit code → verified → lead submitted
- 60-second resend cooldown with countdown timer
- "← Change email" back button
- User-friendly error messages

---

### 6. Updated Email Validation

**Why**: Original validation blocked personal emails like Gmail.

**Changes**:
- Added `ALLOWED_PERSONAL_DOMAINS` — gmail, yahoo, hotmail, outlook, icloud, aol, zoho, proton.me, protonmail all accepted
- Disposable/throwaway domains still blocked
- Label updated to "Work Email / Personal Email"

---

### 7. Migrated Confirmation Email to Resend

**Why**: Discovery call confirmation email was using old broken SMTP system.

**Changes** (`app.py`):
- Removed `send_call_confirmation_email()` function (SMTP-based, ~60 lines)
- Replaced with `email_service.send_confirmation()` (Resend-based)
- Both OTP and confirmation emails now go through the same Resend service

---

### 8. Added Leads Table to Supabase

**Why**: Leads were only saved to a local JSON file — not queryable or cloud-accessible.

**Changes** (`db.py`):
- Added `leads` table to both SQLite and PostgreSQL schemas
- Added `save_lead()` — inserts new lead
- Added `update_lead_booking()` — updates lead when discovery call is booked
- Added `get_all_leads()` — returns all leads ordered by newest first

**Changes** (`app.py`):
- Lead capture endpoint now dual-writes to `leads.json` AND Supabase `leads` table
- Discovery call booking endpoint now calls `db.update_lead_booking()` to update the Supabase record with phone, summary, and `booking_confirmed=true`

---

### 9. Migrated All Historical Data to Supabase

Ran one-time migration script to populate all Supabase tables with existing local data:

| Table | Records migrated |
|---|---|
| `users` | 5 |
| `conversations` | 9 (5 from SQLite + 4 from conversations.json) |
| `messages` | 83 from SQLite + 82 from conversations.json |
| `leads` | 26 from leads.json |
| `otp_codes` | 0 (empty — only fills on live OTP activity) |

Migration script deleted after use.

---

### 10. Updated All Documentation

- `docs/HANDOFF.md` — fully updated (tech stack, repo map, what works, pending tasks)
- `docs/SESSION_LOG.md` — this file

---

## Supabase Table Summary

| Table | Purpose |
|---|---|
| `users` | Every visitor/admin who interacts with the app |
| `conversations` | Each chat session (one row = one thread) |
| `messages` | Every message sent/received (linked to a conversation) |
| `otp_codes` | 6-digit verification codes (10-min expiry, auto-invalidated on reuse) |
| `leads` | Full contact + booking details for widget visitors |

**RLS (Row Level Security)**: Disabled on all tables — this is intentional. Access is controlled by the Flask backend, not Supabase directly.

---

## Current Blocker

**Resend domain verification in progress** — DNS records being added to `example.com`.

Once verified:
- OTPs will deliver to any real email address
- Confirmation emails will deliver to any real email address
- No code changes needed — just update `.env` if not already set:
  ```
  EMAIL_FROM=NexusTech <no-reply@example.com>
  ```

---

## What Still Needs to Be Done

### Before Going Live
- Complete Resend domain DNS verification (in progress)
- Confirm `GEMINI_API_KEY` or `GROQ_API_KEY` is set in production `.env`

### Should Do
- Call `db.cleanup_expired_otps()` on app startup or via a scheduled job
- Set `RATE_LIMIT_STORAGE_URI=redis://...` if running multiple server workers

### Optional / Future
- Multi-language support in the chat widget
- Admin notification emails when high-intent lead comes in
- CRM integration (HubSpot, Salesforce, Pipedrive)
- Google Drive Push Notifications
- Enterprise SSO (Google/Microsoft OAuth)

---

## All Files Changed This Session

| File | What Changed |
|---|---|
| `db.py` | Full rewrite — PostgreSQL + SQLite dual support, added `otp_codes` + `leads` tables, OTP functions, lead functions |
| `app.py` | OTP endpoints, updated email validation, `ALLOWED_PERSONAL_DOMAINS`, leads dual-write, booking update, removed old SMTP confirmation function |
| `email_service.py` | **New file** — Resend integration, OTP + confirmation HTML email templates |
| `frontend/src/components/widget/LeadGate.tsx` | Rewritten — 2-step OTP verification flow |
| `.env` | Added `DATABASE_URL`, `RESEND_API_KEY`, `EMAIL_FROM`, `OTP_EXPIRE_MINUTES`, fixed broken comment |
| `.env.example` | Added same new variables |
| `docs/HANDOFF.md` | Fully updated |
| `docs/SESSION_LOG.md` | This file |
