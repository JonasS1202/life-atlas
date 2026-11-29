# Procedure: Atlas Mail (`/atlas-mail`)

Multi-account IMAP mail engine (`atlas_mail.py` / `atlas.py mail`) built on Python's standard library (`imaplib`).
Combines **strict Read-Only inspection by default** (`readonly=True`, `BODY.PEEK[]`) with **3-stage Safety-Gated Write Operations** (`move` to `target_folder` via RFC 6851 `MOVE`, `copy`, `trash`, `delete`, `flags`, `labels`, `mkdir`).

## 1. Credentials & Configuration (`brain/_secrets/mail.env`)

- All mail credentials live exclusively in `<ROOT>/brain/_secrets/mail.env` (`chmod 600`, git-ignored).
- Never store credentials in tracked Markdown pages.
- If `brain/_secrets/mail.env` does not exist yet or the user wants to add an account, initialize a template block:
  ```bash
  python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail init -a WORK --label "Work Mail" --user "name@example.com"
  ```
- Each account is configured with the prefix `MAIL_<ID>_*`:
  - `MAIL_<ID>_LABEL` — Display name of the mailbox
  - `MAIL_<ID>_HOST` — IMAP server (auto-detected for Gmail, iCloud, Outlook/Office365, GMX, Web.de, T-Online, Posteo, Mailbox.org, Fastmail, Strato, IONOS; required for custom domains)
  - `MAIL_<ID>_PORT` — IMAP port (default: `993` SSL/TLS; set `MAIL_<ID>_SSL=false` for port `143` with automatic `STARTTLS`)
  - `MAIL_<ID>_USER` — Login / email address
  - `MAIL_<ID>_PASSWORD` — Password or 16-character App Password (for Gmail / Google Workspace / iCloud)
  - `MAIL_<ID>_ALLOW_WRITE` — Optional (`true`/`false`, default: `true`). Setting `false` hard-blocks all write commands on that account.
  - `MAIL_<ID>_TRASH_FOLDER` — Optional custom Trash folder name (auto-detected via RFC 6154 `\Trash` by default).

## 2. Read-Only Commands (`readonly=True` — never alters `\Seen` / unread state)

You can invoke the mail engine either via `atlas.py mail ...` or directly via `atlas_mail.py ...` (on Windows use `python -I` — never `python3`, which triggers the Microsoft Store stub; on Linux/macOS without `python` use `python3 -I`, matching `ROUTER.md`):

1. **Check accounts, connection status & server IMAP capabilities (`MOVE`, `UIDPLUS`, `X-GM-EXT-1`):**
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail accounts
   ```
2. **List all IMAP folders (with Modified UTF-7 decoding & special-use flags):**
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail folders -a <account>
   ```
3. **List messages in a folder (batched header-only `UID FETCH` in 25–50 UID chunks by default; pass `--with-body` or `--body-chars 1000` for clean body excerpts in minimal IMAP roundtrips):**
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail list -a <account> -f INBOX -n 50 [--unread] [--flagged] [--since YYYY-MM-DD] [--with-body] [--body-chars 800]
   ```
4. **Search messages (server-side `UID SEARCH` first with automatic client-side fallback for labels/filenames/UTF-8):**
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail search "<query>" -a <account> -f INBOX [--since YYYY-MM-DD]
   ```
5. **Read one or multiple messages in full over a single IMAP session (including `FLAGS`, `LABELS` & optional attachment extraction):**
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail read <UID> [<UID2> ...] -a <account> -f INBOX [--save-attachments "<dir>"]
   ```
6. **Full deduplicated mailbox audit (All Mail or INBOX + Sent + Archive):**
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail audit -a <account> -n 200 [--since YYYY-MM-DD]
   ```
7. **Deterministic 0-token Inbox Bridge (`mail ingest` -> `brain/inbox/`):**
   Scans new messages in `readonly=True` mode using an incremental `UIDVALIDITY` + `last_uid` + `Message-ID` cursor in `brain/_atlas/state.json` (advancing only up to `min(failed_uids) - 1` on partial errors; supports `--reset-cursor` / `--backfill` and background scheduling via `atlas.py pulse --job mail-ingest --execute`), extracts `.ics` calendar invites (including inline `text/calendar`) and `.pdf` documents into `brain/inbox/`, and writes a provenance-linked `.md` stub (`verified:`, `sources:`) ready for `/atlas-sort` or `atlas.py calendar --sync-ics`:
   ```bash
   # Preview new actionable messages without writing files:
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail ingest -a <account> [-f INBOX] [--since YYYY-MM-DD] [--include-all] [--backfill]

   # Save .ics / .pdf attachments + provenance .md stubs into brain/inbox/ and advance cursor:
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail ingest --all-accounts --execute
   ```
8. **Zero-token Mail→Calendar Invite Triage (`mail triage`):**
   Scans `.ics` / mail-ingest stubs in `brain/inbox/`, checks proposed event times deterministically against
   `cal_sync.compute_freebusy()` (0 LLM tokens), and outputs 1-line collision checks plus concrete next actions
   (accept / decline / file into calendar):
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail triage [--days 14]
   ```
9. **Compact Thread Digest (`mail digest`):**
   Groups messages by `Message-ID` / `In-Reply-To` / `References` (with normalized `Subject` fallback stripping
   `Re:`/`Fwd:`/`AW:`) into compact conversation threads for 60–80 % token savings compared to raw message lists:
   ```bash
   python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail digest [--all-accounts] [--since -2d] [--unread]
   ```

## 3. Safety-Gated Write Commands (`MOVE`, `TRASH`, `FLAGS`, `LABELS`, `MKDIR`)

Every write operation in `atlas_mail.py` enforces a **3-Stage Safety Gate**:
1. **Stage 1 (Account Guard):** Checks `MAIL_<ID>_ALLOW_WRITE`.
2. **Stage 2 (Pre-Flight Preview & `UIDVALIDITY` Guard):** Opens the source folder in `readonly=True` first, fetches `Subject`, `From`, `Date`, `FLAGS`, `LABELS`, and folder `UIDVALIDITY` of all target UIDs, and prints the exact summary. Pass `--expect-uidvalidity <N>` on `move`, `trash`, or `flags` to abort safely (exit != 0) if the IMAP server rotated `UIDVALIDITY` since preview.
3. **Stage 3 (Execution Gate):**
   - `--dry-run` prints the preview and exits `0` without touching the mailbox.
   - Calling any write command non-interactively **without `--yes`** blocks execution (`exit 2`, `CONFIRMATION_REQUIRED`) after printing the preview; interactive terminal confirmation is available via `-i/--interactive`, and bulk writes affecting `> 5` UIDs require explicit confirmation (`--force-bulk`).

### 3.1 Move / Sort / Copy (`move` & `copy` -> `target_folder`)
Uses atomic **RFC 6851 `UID MOVE`** when supported by the server, or automatically falls back to **RFC 3501 `COPY` + `STORE (\Deleted)` + RFC 4315 `UID EXPUNGE`**:
```bash
# Step 1 — Dry-run preview:
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail move <UID> [UID2 ...] -t "<target_folder>" -a <account> -f INBOX --dry-run

# Step 2 — Execute (ONLY after showing the preview and getting the user's explicit go):
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail move <UID> [UID2 ...] -t "<target_folder>" -a <account> -f INBOX [--create-folder] --yes
```

### 3.2 Delete: Soft-Delete to Trash (`trash`) vs. Permanent Delete (`delete --hard`)
- **Always use `trash` by default:** Moves the message(s) into the account's Trash folder (`\Trash`, e.g. `[Gmail]/Trash` / `[Gmail]/Papierkorb`), keeping them recoverable:
  ```bash
  python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail trash <UID> -a <account> -f INBOX --dry-run
  python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail trash <UID> -a <account> -f INBOX --yes
  ```
- **Hard-Delete (`delete --hard`):** Only if the user explicitly requests permanent, unrecoverable deletion (`\Deleted` + `UID EXPUNGE`):
  ```bash
  python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail delete <UID> -a <account> -f INBOX --hard --yes
  ```

### 3.3 Manage IMAP `FLAGS` (`flags`)
Supports RFC 3501 system flags (`\Seen`, `\Flagged`, `\Answered`, `\Draft`, `\Deleted`) and custom IMAP keywords:
```bash
# Read-only inspection of current FLAGS:
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail flags <UID> -a <account>

# Modify flags (--read, --unread, --star, --unstar, --answered, --unanswered, --add-flags, --remove-flags, --set-flags):
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail flags <UID> -a <account> --read --star --dry-run
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail flags <UID> -a <account> --read --star --yes
```

### 3.4 Manage Gmail `X-GM-LABELS` & IMAP Keyword Labels (`labels`)
Manages native Gmail labels (`X-GM-EXT-1` with Modified UTF-7 encoding) or standard IMAP keyword flags (`--use-keywords`):
```bash
# Read-only inspection of current LABELS:
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail labels <UID> -a <account>

# Add / remove / set labels:
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail labels <UID> -a <account> --add "Taxes" "Invoices" --dry-run
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail labels <UID> -a <account> --add "Taxes" --remove "Todo" --yes
```

### 3.5 Create a New IMAP Folder (`mkdir` / `create-folder`)
```bash
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail mkdir "<target_folder>" -a <account> --dry-run
python -I "<ROOT>/brain/_atlas/tools/atlas.py" mail mkdir "<target_folder>" -a <account> --yes
```

## 4. Mandatory Rules for the Agent

1. **Read-Only First:** When searching, reading, triaging, digesting, summarizing, or auditing emails, use only the Read-Only commands (`list`, `read`, `search`, `audit`, `triage`, `digest`, `flags <UID>`, `labels <UID>`).
2. **Human-in-the-Loop Gate (Never pass `--yes` unprompted):**
   - Before executing any write command (`move`, `copy`, `trash`, `delete`, `flags`, `labels`, `mkdir`) with `--yes`, run `--dry-run` (or inspect the messages), show the user the exact list of affected messages (**UID, Sender, Subject, Date**) and the planned target (`target_folder`, `FLAGS`, or `LABELS`), and wait for their confirmation. Pass `--expect-uidvalidity <N>` on `move`, `trash`, and `flags` whenever the folder `UIDVALIDITY` was captured during preview so UID rotation aborts safely.
3. **Soft-Delete over Hard-Delete:** Always use `trash` when asked to delete emails unless the user explicitly demands permanent `delete --hard`.
4. **Knowledge Bridge:** When auditing or reading emails relevant to the user's projects, finances, contracts, or schedule, file lasting facts into the matching `brain/` pages and deadlines/events into `brain/calendar/README.md`.
