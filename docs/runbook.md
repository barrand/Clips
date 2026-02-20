# Clips Operations Runbook

**Version:** 1.0  
**Last Updated:** 2025-02-17  
**Platform:** macOS (MacBook Pro)

---

## 1. System Overview

### 1.1 What Runs

Clips is a semi-autonomous TikTok content pipeline that runs as a long-lived Python process on macOS. It uses:

- **Entry point:** `clips` command (installed via `pip install -e .`)
- **Scheduler:** APScheduler with SQLite job store for persistent scheduling
- **Database:** SQLite (`clips.db` by default) via SQLAlchemy
- **Runtime:** Python 3.12+ with virtual environment (`.venv`)

### 1.2 Components

| Component | Purpose |
|-----------|---------|
| IdeaScoutAgent | Generates ranked content concepts |
| ScriptAgent | Writes scripts with hooks, captions, shot lists |
| ClipAssemblyAgent | Cuts and assembles video clips (FFmpeg, moviepy, pysubs2) |
| QualityPolicyAgent | Technical and policy checks |
| ApprovalOrchestrator | Telegram-based human review (Gates 1–3) |
| PublisherAgent | Posts to TikTok (manual in MVP) |
| MetricsAgent | Ingests platform performance data |
| PerformanceStrategistAgent | Produces strategy directives |

### 1.3 Where Things Live

| Item | Location |
|------|----------|
| Project root | `~/Documents/Projects/Clips` (or your clone path) |
| Database | `./clips.db` (relative to CWD or `DATABASE_URL`) |
| Media library | `./media_library` (or `MEDIA_LIBRARY_PATH`) |
| Output (renders) | `./output` (or `OUTPUT_PATH`) |
| Config | `.env` in project root |
| Logs | stdout/stderr (or configured sink) |

### 1.4 How It Runs

- **Development:** Run `clips` directly in a terminal; process runs until interrupted.
- **Production:** Run via launchd daemon; process restarts on failure; APScheduler jobs persist across restarts via SQLite job store.

---

## 2. Starting/Stopping the Service

### 2.1 Start (Development)

```bash
cd /path/to/Clips
source .venv/bin/activate
clips
```

### 2.2 Start (Production via launchd)

```bash
launchctl load ~/Library/LaunchAgents/com.clips.daemon.plist
```

### 2.3 Stop (Development)

Interrupt the process: `Ctrl+C`

### 2.4 Stop (Production)

```bash
launchctl unload ~/Library/LaunchAgents/com.clips.daemon.plist
```

### 2.5 Check Status

```bash
# Is the daemon loaded?
launchctl list | grep clips

# Is the process running?
ps aux | grep clips

# Quick health check (runs main, exits after init)
clips
```

### 2.6 Restart

```bash
launchctl unload ~/Library/LaunchAgents/com.clips.daemon.plist
launchctl load ~/Library/LaunchAgents/com.clips.daemon.plist
```

---

## 3. Daily Operations

### 3.1 Automatic (No Human Action)

- **Backlog check:** Every `SCHEDULER_CHECK_INTERVAL_HOURS` (default 2), scheduler checks if approved script backlog is below target (5).
- **Idea generation:** When backlog is low, IdeaScoutAgent generates ideas (respecting daily cap of 15).
- **Script generation:** ScriptAgent produces up to 5 candidates per cycle.
- **Clip assembly:** Approved scripts trigger ClipAssemblyAgent to produce previews.
- **Metrics ingestion:** MetricsAgent fetches performance data for posted content (schedule TBD).
- **Strategy analysis:** PerformanceStrategistAgent runs weekly; produces StrategyDirective records.

### 3.2 Human Attention Required

| Gate | When | Action |
|------|------|--------|
| Gate 1 (Script) | After script drafted | Approve/reject/revise via Telegram |
| Gate 2 (Preview) | After clip assembled | Approve assembled preview via Telegram |
| Gate 3 (Pre-Publish) | Before posting | Approve final asset via Telegram |
| Legal/risk review | Before publish_scheduled | Manual sign-off (outside system) |
| Gate 4 (Strategy) | Weekly | Optional approval of strategy shifts |

### 3.3 Typical Daily Flow

1. Scheduler wakes; checks backlog and daily cap.
2. If backlog < 5 and under cap: IdeaScoutAgent and ScriptAgent run.
3. Scripts sent to Telegram for Gate 1 approval.
4. Approved scripts go to ClipAssemblyAgent; previews sent for Gate 2.
5. Approved previews require legal review, then Gate 3.
6. PublisherAgent posts (or produces manual post instructions in MVP).

---

## 4. Failure Handling

### 4.1 LLM (Google Gemini) API Down

**Symptoms:** Timeouts, 5xx responses, rate limit errors in logs.

**Actions:**

1. Check Google AI status: https://status.cloud.google.com
2. Script and idea generation will fail; content items may remain in `idea_generated` or `script_drafted`.
3. No automatic retry beyond component retry policy (see Section 5).
4. When API recovers, next scheduler cycle will retry; items in mid-flow may need manual state reset (see Section 8).

### 4.2 Telegram Down or Unreachable

**Symptoms:** `python-telegram-bot` errors, "Connection refused", timeouts when sending approval requests.

**Actions:**

1. Check Telegram status and network connectivity.
2. Approval requests will not reach reviewers; content will stall at approval gates.
3. When Telegram recovers, resend approval requests or re-trigger ApprovalOrchestrator for items in `script_drafted`, `clips_assembled`, or `publish_scheduled`.
4. If bot token was revoked: regenerate token in BotFather, update `.env`, restart process.

### 4.3 FFmpeg Errors

**Symptoms:** ClipAssemblyAgent failures; "FFmpeg not found", codec errors, "Invalid data found when processing input".

**Actions:**

1. Verify FFmpeg installed: `ffmpeg -version`
2. Check source media exists and is readable: `ls -la media_library/`
3. Inspect `preview_path` and `final_render_path` for partial/corrupt files.
4. Content item may transition to `failed`; check `audit_events` for details.
5. Fix media or FFmpeg; manually reset item to `script_approved` and re-run ClipAssemblyAgent if supported.

### 4.4 Database Issues

**Symptoms:** "database is locked", "disk I/O error", "no such table".

**Actions:**

1. **Locked:** Ensure only one Clips process is running; no other tools (e.g., DB browser) holding exclusive lock.
2. **Disk I/O:** Check disk space (`df -h`), run `sqlite3 clips.db "PRAGMA integrity_check;"`.
3. **No such table:** Run migrations or `Base.metadata.create_all(engine)` to recreate schema.
4. Restore from backup if corruption confirmed (see Section 7).

### 4.5 APScheduler Job Store Issues

**Symptoms:** Jobs not firing, "Job store not found", duplicate job runs.

**Actions:**

1. Check job store path (typically SQLite, may share DB or separate file).
2. Clear stale jobs: stop process, optionally remove job store DB, restart.
3. Verify system clock is correct; scheduler uses local time.

---

## 5. Retry Policy

### 5.1 Per-Component Behavior

| Component | Retries | Backoff | Limit |
|-----------|---------|---------|-------|
| Gemini API | 3 | Exponential (1s, 2s, 4s) | Per request |
| Telegram send | 3 | Linear (2s) | Per message |
| FFmpeg/clip assembly | 1 | None | Per item; then `failed` |
| Database write | 2 | Immediate | Per operation |
| PublisherAgent (post) | 2 | 5 min | Per item; then `failed` |

### 5.2 Scheduler-Level Retry

- Failed jobs do not auto-retry within the same cycle.
- Next scheduler run (every 2 hours by default) will re-evaluate backlog and may retry generation for items that did not reach terminal state.

### 5.3 Manual Retry

- Items in `failed` require manual intervention: reset status and re-trigger the appropriate agent, or mark for discard.

---

## 6. Monitoring and Alerts

### 6.1 What to Watch

| Metric | Where | Threshold |
|--------|-------|-----------|
| Process uptime | `launchctl list` | Process should be loaded and running |
| Daily scripts generated | `daily_run_stats` | Should not exceed 15 |
| Approved backlog | `content_items` WHERE status = script_approved | Target 5 |
| Items in `failed` | `content_items` WHERE status = failed | Investigate if > 0 |
| Pending approvals | Items at Gates 1–3 | Review latency |

### 6.2 Log Locations

- **Development:** stdout/stderr of terminal running `clips`
- **Production (launchd):** Configure `StandardOutPath` and `StandardErrorPath` in plist (e.g., `~/Library/Logs/clips/out.log`, `~/Library/Logs/clips/err.log`)

### 6.3 Log Level

Set via `LOG_LEVEL` in `.env`: `DEBUG`, `INFO`, `WARNING`, `ERROR`. Default: `INFO`.

### 6.4 Structured Logging

Logs use structlog; key fields include `clips_starting`, `database_initialized`, `clips_ready`, and agent-specific events. Search for `event_type` or `status` in log output.

### 6.5 Telegram Alerts

If configured, the ApprovalOrchestrator sends approval requests to the configured `TELEGRAM_CHAT_ID`. Consider a separate alert channel for system failures (e.g., bot sends "Clips: FFmpeg failed for content_item X" on critical errors). This may require custom wiring in the codebase.

---

## 7. Database Maintenance

### 7.1 Backup

```bash
# Full backup (recommended: daily cron)
cp clips.db clips.db.bak.$(date +%Y%m%d)

# Or with sqlite3 for consistency
sqlite3 clips.db ".backup clips.db.bak.$(date +%Y%m%d)"
```

Store backups off the host (e.g., cloud storage) for disaster recovery.

### 7.2 Cleanup

- **Audit events:** Retain per policy; archive or prune old `audit_events` if needed.
- **Performance metrics:** Prune metrics older than N days if not needed for strategy.
- **Daily run stats:** Historical; keep for reporting.
- **Content items:** Do not delete; use status `failed` or `script_rejected` for filtering.

### 7.3 Migration

- Schema changes: use Alembic or manual migrations.
- Before migration: stop process, backup DB, run migration, verify schema, restart.

### 7.4 Integrity Check

```bash
sqlite3 clips.db "PRAGMA integrity_check;"
```

---

## 8. Emergency Procedures

### 8.1 Pause Everything

1. Stop the service:
   ```bash
   launchctl unload ~/Library/LaunchAgents/com.clips.daemon.plist
   ```
2. No scheduler runs; no new generation; pending Telegram approvals remain until process is restarted.

### 8.2 Recover from Bad State

**Scenario: Items stuck in mid-pipeline after outage**

1. Identify stuck items:
   ```sql
   SELECT id, idempotency_key, status, updated_at
   FROM content_items
   WHERE status NOT IN ('posted', 'script_rejected', 'failed')
   ORDER BY updated_at DESC;
   ```
2. Decide per item: reset to prior state and re-run, or mark `failed`.
3. To reset (example: `script_drafted` back to `idea_generated`):
   ```sql
   UPDATE content_items SET status = 'idea_generated' WHERE id = ?;
   ```
4. Record in `audit_events` for traceability.
5. Restart process; next cycle will pick up items based on backlog logic.

**Scenario: Duplicate or runaway generation**

1. Pause (Section 8.1).
2. Check `daily_run_stats` and `content_items` for duplicates.
3. Deduplicate by `idempotency_key`; mark duplicates `failed` if needed.
4. Resume.

**Scenario: Database corrupted**

1. Stop process.
2. Restore from latest backup.
3. Run `PRAGMA integrity_check`.
4. Restart.

### 8.3 Full Reset (Last Resort)

1. Stop process.
2. Backup `clips.db`.
3. Remove `clips.db` (and job store if separate).
4. Restart; `init_db` will recreate schema.
5. All pipeline state is lost; start fresh.

---

## 9. Common Issues and Fixes

### 9.1 "ANTHROPIC_API_KEY not set"

- Ensure `.env` exists and contains `ANTHROPIC_API_KEY=sk-ant-...`
- If using launchd, ensure `EnvironmentVariables` in plist includes the key, or source `.env` in the launch script.

### 9.2 "ModuleNotFoundError: No module named 'clips'"

- Activate venv: `source .venv/bin/activate`
- Reinstall: `pip install -e .`

### 9.3 "FFmpeg not found"

- Install: `brew install ffmpeg`
- Verify: `which ffmpeg`

### 9.4 Telegram bot not responding

- Verify `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`
- Test bot: send `/start` in Telegram; bot should reply
- Ensure chat ID is correct (use @userinfobot or similar to get your chat ID)

### 9.5 "database is locked"

- Only one process should use the DB
- Close any SQLite browsers or other tools
- If persistent: check for zombie processes (`ps aux | grep clips`)

### 9.6 No scripts generated

- Check backlog: if already at 5 approved, generation is skipped
- Check daily cap: if 15 scripts already generated today, generation is skipped
- Check logs for IdeaScoutAgent/ScriptAgent errors
- Verify `ANTHROPIC_API_KEY` is valid and has quota

### 9.7 Approval request not received on Telegram

- Verify `TELEGRAM_CHAT_ID` matches the chat where you expect messages
- Check bot is not blocked
- Check logs for Telegram send errors (network, rate limits)

### 9.8 Clip assembly fails with "No such file"

- Verify `MEDIA_LIBRARY_PATH` points to directory with source episodes
- Check `source_episodes` JSON on ContentItem references valid paths
- Ensure paths use absolute or correct relative resolution

### 9.9 launchd process exits immediately

- Check plist `WorkingDirectory` is set to project root
- Check `StandardErrorPath` for error output
- Ensure `ProgramArguments` includes full path to Python and `clips` module, e.g.:
  ```
  /path/to/Clips/.venv/bin/python -m clips.main
  ```
- Ensure `.env` is loaded (set `EnvironmentVariables` or use wrapper script that sources `.env`)

---

*End of runbook*
