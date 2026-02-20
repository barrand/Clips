# Clips: Agent Specifications

**Version:** 1.0  
**Last Updated:** 2026-02-17  
**Status:** Draft — requires approval before Phase 1 coding begins

---

## 1. IdeaScoutAgent

### 1.1 Purpose

Curate and select memorable moments from the media library index and optional external inputs (Reddit threads, fan theories, trending topics). The original show audio is the content — no AI voiceover narration is used.

### 1.2 Trigger

Called by the scheduler when **both** conditions are true:
- `approved_backlog < SCRIPT_BACKLOG_TARGET` (default 5)
- `daily_scripts_generated < SCRIPT_DAILY_CAP` (default 15)

### 1.3 Inputs

| Input | Source | Required |
|-------|--------|----------|
| Media library index (episode titles, descriptions, character lists, notable scenes) | Local index file | Yes |
| Active `StrategyDirective` records (topic priorities, format preferences) | Database | No (empty on first runs) |
| Recent rejection reasons | Database (`ContentItem.rejection_reasons`) | No |
| Existing ideas/scripts in pipeline | Database (`ContentItem` in non-terminal states) | Yes (for deduplication) |

### 1.4 Outputs

5 new `ContentItem` rows in `idea_generated` status, each with:

| Field | Description |
|-------|-------------|
| `idea_title` | Short, descriptive title (e.g., "Top 5 George Costanza Meltdowns") |
| `idea_concept` | 2-3 sentence description of the video concept and angle |
| `idea_source` | Origin: `internal_prompt`, `reddit`, `trend`, `strategy_directive` |
| `idea_provenance` | Source URL or reference (if external) |
| `idempotency_key` | SHA-256 of `idea_title + idea_concept + date` |

### 1.5 Gemini Prompt Strategy

- **System instruction**: "You are a TikTok content strategist specializing in viral short-form clips from classic TV shows and movies. Your job is to select great existing moments from the library — moments that speak for themselves with original dialogue and audio. You understand what hooks viewers in the first 3 seconds and what formats perform well on TikTok (rankings, comparisons, best-of compilations, dramatic entries, fan theory breakdowns)."
- **User prompt**: Media library context + active strategy directives + rejection history + "Generate 5 unique, diverse content ideas. Each idea should have a different format or angle. Avoid concepts similar to: [list of recent/in-progress ideas]."
- **Output format**: Structured JSON array with `title`, `concept`, `source`, `provenance`, `format_type`
- **Temperature**: 0.9 (maximize creative diversity)
- **Max tokens**: 2000
- **Model**: configurable via `GEMINI_MODEL` (default: `gemini-2.0-flash`)

### 1.6 Error Handling

| Condition | Action |
|-----------|--------|
| Gemini API failure | Retry 3x with exponential backoff (2s, 4s, 8s), then log error and alert via Telegram |
| Malformed JSON output | Retry once with stricter format instructions appended, then skip cycle |
| Duplicate idea detected | Skip duplicate (check `idempotency_key`), generate replacement in next cycle |
| Daily cap reached mid-batch | Save only ideas that fit under cap, stop generation |

### 1.7 Dependencies

None — this is the entry point of the pipeline.

---

## 2. ScriptAgent (EditPlanAgent)

### 2.1 Purpose

Create edit plans from ideas — not narration scripts. Edit plans specify which clips to use, in what order, with minimal text overlays (title card, ranking numbers, brief labels only). Original show audio is the content; there is no AI voiceover. Incorporates strategy directives and rejection feedback. Each edit plan is a production brief that ClipAssemblyAgent can execute.

### 2.2 Trigger

- **Normal flow**: Called immediately after IdeaScoutAgent produces ideas in the same cycle.
- **Re-generation flow**: Called when ApprovalOrchestrator records a rejection at Gate 1 with feedback.

### 2.3 Inputs

| Input | Source | Required |
|-------|--------|----------|
| `ContentItem` rows in `idea_generated` status | Database | Yes |
| Active `StrategyDirective` records | Database | No |
| `rejection_reasons` (if re-generation) | `ContentItem.rejection_reasons` | No |
| Media library subtitle index | Local subtitle files (parsed) | Yes |

### 2.4 Outputs

Updates each `ContentItem` to `script_drafted` status with:

| Field | Description |
|-------|-------------|
| `edit_notes` | Internal editor reference — brief notes for assembly (stored in `script_body` field) |
| `title_card` | Brief on-screen text for first 2-3 seconds (stored in `script_hook` field) |
| `script_caption` | TikTok caption text (under 2200 chars, engaging, with CTA) |
| `script_hashtags` | Comma-separated hashtags (5-10, mix of broad and niche) |
| `script_shot_list` | JSON array of shots (see format below) |
| `strategy_directives` | JSON snapshot of directives consumed for this edit plan |

**Shot list format** (each entry):
```json
{
  "shot_number": 1,
  "episode": "S04E11",
  "season": 4,
  "episode_number": 11,
  "episode_title": "The Contest",
  "timestamp_start": "00:12:34",
  "timestamp_end": "00:12:48",
  "description": "George confesses to his mother about the hospital incident",
  "subtitle_text": "Matching dialogue from subtitle file",
  "text_overlay": "#5",
  "transition": "cut"
}
```

`text_overlay` is optional: brief labels like "#5", "vs.", or empty when no overlay is needed.

### 2.5 Gemini Prompt Strategy

- **System instruction**: "You are an edit planner for viral TikTok clip compilations from TV shows. There is NO voiceover narration — the original show audio is the content. You create edit plans that select great moments, specify clip order, and use minimal text overlays only (title card for first 2-3 seconds, brief labels like '#5' or 'vs.' where helpful). You hook viewers instantly, maintain tension through quick cuts, and end with a satisfying payoff. You always reference specific episodes and timestamps."
- **User prompt**: Idea concept + media library context (available episodes, character info) + subtitle excerpts for relevant scenes + strategy directives + rejection feedback (if any) + "Create an edit plan with shot list referencing specific episodes and timestamps. No narration — original audio only. Minimal text overlays."
- **Output format**: Structured JSON with all script fields
- **Temperature**: 0.7 (creative but focused)
- **Max tokens**: 4000
- **Model**: configurable via `GEMINI_MODEL` (default: `gemini-2.0-flash`)
- **Re-generation modifier**: If rejection feedback present, prepend: "Previous version was rejected for the following reasons: [reasons]. Avoid these issues and take a different approach."

### 2.6 Error Handling

| Condition | Action |
|-----------|--------|
| Gemini API failure | Retry 3x with exponential backoff, then leave items in `idea_generated` for next cycle |
| Incomplete edit plan (missing title_card, caption, or no shots) | Retry once with validation errors appended to prompt |
| Shot list references non-existent episode | Flag in audit log, remove invalid shot, proceed if >50% shots valid; else mark `failed` |
| Re-generation exceeds 3 attempts for same idea | Mark idea as `failed`, log pattern for strategy review |

### 2.7 Dependencies

- IdeaScoutAgent (normal flow)
- ApprovalOrchestrator (re-generation flow)
- Media library subtitle index

---

## 3. ClipAssemblyAgent

### 3.1 Purpose

Locate source video segments, cut and transform clips per the shot list, add subtitles, and export preview and final renders.

### 3.2 Trigger

Called when a `ContentItem` reaches `script_approved` status (after Gate 1 approval).

### 3.3 Inputs

| Input | Source | Required |
|-------|--------|----------|
| `ContentItem` with `script_shot_list` | Database | Yes |
| Local media files (MP4) | `MEDIA_LIBRARY_PATH` | Yes |
| Subtitle files (SRT/ASS) | `MEDIA_LIBRARY_PATH` | Preferred (proceed without if missing) |
| Assembly config (resolution, aspect ratio, subtitle style) | Settings | Yes |

### 3.4 Outputs

Updates `ContentItem` to `clips_assembled` status with:

| Field | Description |
|-------|-------------|
| `source_episodes` | JSON list of actual media files used |
| `clip_timeline` | JSON timeline of edit operations performed |
| `preview_path` | Path to low-res preview render (720p) |
| `final_render_path` | Path to full-quality render (1080p 9:16) |

### 3.5 Processing Steps

1. Parse `script_shot_list` into individual shot requests.
2. For each shot:
   a. Locate episode file in `MEDIA_LIBRARY_PATH` by season/episode number.
   b. Extract segment via FFmpeg (`-ss start -to end`).
   c. If subtitle file exists, extract matching subtitle lines via pysubs2 and burn in via FFmpeg.
3. Concatenate shots in timeline order using moviepy or FFmpeg concat demuxer.
4. Add overlays: hook text (first 3s), caption text, any intro/outro frames.
5. Export preview at 720p (fast encode, for Telegram review).
6. Export final render at 1080p 9:16 (quality encode, for posting).

### 3.6 Output Specifications

| Property | Value |
|----------|-------|
| Resolution (final) | 1080x1920 (9:16 vertical) |
| Resolution (preview) | 720x1280 |
| Codec | H.264 (mp4) |
| Audio | AAC, 128kbps |
| Duration target | 30-90 seconds |
| Duration max | 180 seconds |
| Subtitle style | White text, black outline, bottom-center |

### 3.7 Error Handling

| Condition | Action |
|-----------|--------|
| Missing episode file | Skip shot, log error; mark `failed` if >50% shots missing |
| FFmpeg processing error | Retry once with different encoding settings, then mark `failed` |
| Subtitle file missing | Proceed without subtitles, add warning to audit log |
| Output exceeds duration max | Truncate to max or mark for manual review |
| Disk space insufficient | Mark `failed`, alert via Telegram |

### 3.8 Dependencies

- ScriptAgent (via approved script)
- Local media library (episode files + subtitles)
- FFmpeg (system binary)

---

## 4. QualityPolicyAgent

### 4.1 Purpose

Automated quality and policy gate that runs before human preview review. Catches technical issues and policy violations early.

### 4.2 Trigger

Called automatically after ClipAssemblyAgent completes successfully.

### 4.3 Inputs

| Input | Source | Required |
|-------|--------|----------|
| `ContentItem` with preview/render paths and all script metadata | Database | Yes |
| Preview video file | Filesystem | Yes |
| Policy rules configuration | Settings / policy config | Yes |

### 4.4 Checks Performed

| Check | Criteria | Severity |
|-------|----------|----------|
| Duration | 15s-180s (target 30-90s) | Fail if outside bounds |
| Aspect ratio | 9:16 vertical | Fail if wrong |
| Resolution | Minimum 720p | Fail if below |
| Audio levels | No clipping (peak < -1dB), speech audible (avg > -30dB) | Warning |
| Subtitle presence | Subtitles present and properly timed (if configured) | Warning |
| Script completeness | All required fields populated | Fail if missing |
| Provenance | `source_episodes` populated with valid file references | Fail if missing |
| Blocklist check | No blocklisted terms in caption or hashtags | Fail if found |
| File integrity | Video file playable, no corruption | Fail if corrupt |

### 4.5 Outputs

| Result | Action |
|--------|--------|
| All checks pass | Log audit event "quality_passed", item proceeds to Gate 2 |
| Any check fails | Mark item `failed` with specific failure reasons in audit event |
| Warnings only | Item proceeds to Gate 2; warnings included in Telegram message for reviewer |

### 4.6 Error Handling

| Condition | Action |
|-----------|--------|
| FFprobe analysis failure | Retry once, then pass with warning (let human decide) |
| Missing preview file | Mark `failed` |
| Config missing | Use defaults, log warning |

### 4.7 Dependencies

- ClipAssemblyAgent (needs assembled clips)
- FFprobe (part of FFmpeg system install)

---

## 5. ApprovalOrchestrator

### 5.1 Purpose

Send content to Telegram for human review at each gate and record approve/reject/revise decisions.

### 5.2 Triggers

| Gate | Trigger Condition |
|------|-------------------|
| Gate 1 (Script) | `ContentItem` reaches `script_drafted` |
| Gate 2 (Preview) | `ContentItem` reaches `clips_assembled` AND QualityPolicyAgent passed |
| Gate 3 (Pre-Publish) | `ContentItem` reaches `preview_approved` AND legal review passed |
| Gate 4 (Strategy) | `PerformanceStrategistAgent` produces major strategy shift (weekly) |

### 5.3 Telegram Message Formats

**Gate 1 — Edit Plan Review:**
```
--- EDIT PLAN REVIEW (Gate 1) ---
ID: {content_item.id}
Title: {idea_title}

CONCEPT: {idea_concept}
SOURCE: {idea_source} / {idea_provenance}

TITLE CARD: {title_card}

CLIPS (with overlays):
{formatted_shot_list_with_overlays}

EDITOR NOTES: {edit_notes}

CAPTION: {script_caption}
HASHTAGS: {script_hashtags}

[Approve] [Reject] [Revise]
```

**Gate 2 — Preview Review:**
- Send preview video file (up to 50MB)
- Include: script summary, quality check results (pass/warnings), source references

**Gate 3 — Pre-Publish Review:**
- Send final render file
- Include: caption, hashtags, checklist summary, confirmation of Gate 1+2 approvals

**Gate 4 — Strategy Review:**
- Send strategy report text with proposed changes and supporting metrics

### 5.4 Inline Keyboard Buttons

- Gate 1 and 2: `[Approve]` `[Reject]` `[Revise]`
- Gate 3: `[Approve]` `[Reject]`
- Gate 4: `[Approve]` `[Reject]`

### 5.5 Response Handling

| User Action | System Response |
|-------------|-----------------|
| Presses `Approve` | Create `ApprovalEvent` (gate, approved, user_id); transition status; create `AuditEvent` |
| Presses `Reject` | Bot asks for reason; create `ApprovalEvent` (gate, rejected, reason); update `rejection_reasons` on `ContentItem` |
| Presses `Revise` (Gate 1/2) | Bot asks for feedback; create `ApprovalEvent` (gate, revise, feedback); trigger re-generation |
| Sends text `approve` or `a` | Same as Approve button |
| Sends text `reject [reason]` or `r [reason]` | Same as Reject button |
| Sends text `revise [feedback]` | Same as Revise button |
| Unrecognized command | Reply with usage help |

### 5.6 Post-Decision Actions

| Gate | On Approve | On Reject | On Revise |
|------|------------|-----------|-----------|
| Gate 1 | Status -> `script_approved` | Status -> `script_rejected`; trigger re-generation if under daily cap | Feedback stored; ScriptAgent re-drafts same idea |
| Gate 2 | Status -> `preview_approved` | Status -> `failed` | Return to ClipAssemblyAgent with notes |
| Gate 3 | Status -> `legal_review_passed` -> `publish_scheduled` | Status -> `failed` | N/A (reject and re-queue) |
| Gate 4 | Apply directives to next ScriptAgent cycle | Discard directives; keep previous week's | N/A |

### 5.7 Security

- Only accept commands from configured `TELEGRAM_CHAT_ID`.
- Ignore messages from other users/chats.
- Log unauthorized access attempts.

### 5.8 Error Handling

| Condition | Action |
|-----------|--------|
| Telegram API failure | Retry 3x with backoff (2s, 4s, 8s), then queue message for next cycle |
| Video file too large for Telegram (>50MB) | Compress preview further or send download link |
| No response in 48h | Send reminder message |
| No response in 72h | Mark item as stale in audit log |

### 5.9 Dependencies

- All pipeline agents (receives their outputs for review)
- Telegram Bot API
- python-telegram-bot library

---

## 6. PublisherAgent

### 6.1 Purpose

Post approved content to TikTok or prepare assets for manual posting.

### 6.2 Trigger

When a `ContentItem` reaches `legal_review_passed` AND Gate 3 is approved. Scheduled to publish at configured daily window.

### 6.3 Inputs

| Input | Source | Required |
|-------|--------|----------|
| `ContentItem` with `final_render_path`, `script_caption`, `script_hashtags` | Database | Yes |
| Publishing schedule config (time of day, timezone) | Settings | Yes |
| Dry-run flag | Settings | Yes |

### 6.4 Outputs

| Mode | Action | Status Transition |
|------|--------|-------------------|
| Dry-run | Log what would be posted; no external action | Stays in `publish_scheduled` |
| Manual (MVP) | Send final render + caption + hashtags to Telegram with posting instructions | -> `publish_scheduled`; user confirms -> `posted` |
| API (future) | Post via TikTok Content Posting API | -> `posted` with `platform_post_id` and `posted_at` |

### 6.5 Publishing Rules

- Maximum 1 post per day.
- Publish at configured window (e.g., 10:00 AM local time).
- Pick the oldest approved item from the queue (FIFO).
- If no approved content in queue: skip cycle, log info, no alert.

### 6.6 Manual Post Confirmation

After sending the "Ready to post" message to Telegram:
- User posts manually to TikTok.
- User sends `/posted <tiktok_url>` to the bot.
- Bot extracts post ID, sets `platform_post_id`, `posted_at`, transitions to `posted`.

### 6.7 Error Handling

| Condition | Action |
|-----------|--------|
| No approved content | Skip cycle, log info |
| Telegram delivery failure | Retry 3x, queue for next cycle |
| TikTok API failure (future) | Retry 3x with backoff, then mark `failed` and alert |
| User never confirms manual post | After 24h, send reminder; after 48h, mark stale |

### 6.8 Dependencies

- ApprovalOrchestrator (Gate 3 approval)
- Telegram Bot API (for manual mode)
- TikTok Content Posting API (future)

---

## 7. MetricsAgent

### 7.1 Purpose

Ingest platform performance data for posted content to feed the feedback loop.

### 7.2 Trigger

Scheduled daily for all items in `posted` status.

### 7.3 Inputs

| Input | Source | Required |
|-------|--------|----------|
| `ContentItem` rows with `posted` status | Database | Yes |
| Platform metrics | MVP: manual entry via Telegram; Future: TikTok Analytics API | Yes |

### 7.4 Outputs

`PerformanceMetric` rows with:

| Field | Description |
|-------|-------------|
| `content_item_id` | Link to posted content |
| `platform` | "tiktok" |
| `views` | Total view count |
| `likes` | Total likes |
| `shares` | Total shares |
| `comments` | Total comments |
| `avg_watch_time_seconds` | Average watch time |
| `fetched_at` | Timestamp of data collection |

### 7.5 Manual Metrics Entry (MVP)

User sends Telegram command:
```
/metrics <content_id> views=1234 likes=56 shares=12 comments=8 watch=15.2
```

Bot parses, validates, creates `PerformanceMetric` row, confirms with summary.

### 7.6 Error Handling

| Condition | Action |
|-----------|--------|
| Missing `platform_post_id` | Skip item, log warning |
| Parse error on manual input | Reply with format help and example |
| Duplicate metrics for same day | Update existing row, don't create duplicate |
| TikTok API failure (future) | Retry 3x, skip item this cycle |

### 7.7 Dependencies

- PublisherAgent (needs `posted` items with `platform_post_id`)

---

## 8. PerformanceStrategistAgent

### 8.1 Purpose

Analyze metrics trends and produce actionable strategy directives that steer IdeaScoutAgent and ScriptAgent toward higher-performing content.

### 8.2 Trigger

Scheduled weekly (configurable day/time). Can also be triggered manually via Telegram command `/strategy`.

### 8.3 Inputs

| Input | Source | Required |
|-------|--------|----------|
| `PerformanceMetric` records from past 7-30 days | Database | Yes (min 5 posted items) |
| `ContentItem` metadata (idea_title, idea_concept, idea_source, format_type) | Database | Yes |
| Previous `StrategyDirective` records | Database | No |

### 8.4 Outputs

`StrategyDirective` rows, each with:

| Field | Description |
|-------|-------------|
| `directive_date` | Date issued (YYYY-MM-DD) |
| `topic` | Content topic (e.g., "george_costanza", "kramer_entries", "cross_show_comparison") |
| `format_type` | Video format (e.g., "ranking", "comparison", "best_of", "fan_theory") |
| `action` | "increase" / "decrease" / "hold" / "experiment" |
| `reasoning` | Gemini-generated explanation of why this action is recommended |

### 8.5 Gemini Prompt Strategy

- **System instruction**: "You are a data-driven TikTok content strategist. You analyze performance metrics to identify what content topics and formats resonate with audiences. You provide concrete, actionable recommendations."
- **User prompt**: Performance summary table (topic, format, avg views, avg likes, avg watch time, trend direction) + previous directives and their outcomes + "Analyze the data and recommend strategy adjustments for next week. For each topic/format combination, recommend: increase, decrease, hold, or experiment."
- **Output format**: Structured JSON array of directives
- **Temperature**: 0.5 (analytical, low variance)
- **Max tokens**: 2000
- **Model**: configurable via `GEMINI_MODEL` (default: `gemini-2.0-flash`)

### 8.6 Gate 4 Logic

Send strategy report to Telegram for optional approval when any of:
- A directive recommends "decrease" for a topic that averaged >10K views
- A directive introduces a brand-new format type not previously used
- Total recommended changes affect >50% of the content mix

### 8.7 Error Handling

| Condition | Action |
|-----------|--------|
| Insufficient data (< 5 posted items) | Skip analysis, log info, use previous directives |
| Gemini API failure | Retry 3x, then carry forward previous week's directives |
| Malformed output | Retry once with stricter format, then skip |

### 8.8 Dependencies

- MetricsAgent (needs populated `PerformanceMetric` data)

---

## Inter-Agent Data Flow

```mermaid
sequenceDiagram
  participant Sched as Scheduler
  participant IS as IdeaScoutAgent
  participant SC as ScriptAgent
  participant AO as ApprovalOrchestrator
  participant CA as ClipAssemblyAgent
  participant QP as QualityPolicyAgent
  participant PU as PublisherAgent
  participant ME as MetricsAgent
  participant PS as PerformanceStrategistAgent

  Sched->>IS: backlog < 5 AND cap not hit
  IS->>SC: 5 ideas in idea_generated
  SC->>AO: 5 scripts in script_drafted
  AO-->>SC: rejection + feedback (if rejected)
  AO->>CA: script_approved (Gate 1 pass)
  CA->>QP: clips_assembled
  QP->>AO: quality passed -> send Gate 2
  AO->>AO: preview_approved (Gate 2 pass)
  AO->>AO: legal_review_passed (Gate 3 pass)
  AO->>PU: publish_scheduled
  PU->>ME: posted
  ME->>PS: weekly metrics
  PS->>IS: strategy directives
  PS->>SC: strategy directives
```

---

## Agent Summary Table

| Agent | Phase | Gemini? | Trigger | Key Output |
|-------|-------|---------|---------|------------|
| IdeaScoutAgent | 1 | Yes | Scheduler (backlog check) | 5 content ideas |
| ScriptAgent | 1 | Yes | After ideas / on rejection | Edit plans with shot lists (no voiceover, minimal text) |
| ApprovalOrchestrator | 1 | No | State transitions | Telegram messages + recorded decisions |
| ClipAssemblyAgent | 2 | No | script_approved | Preview + final video renders |
| QualityPolicyAgent | 2 | No | clips_assembled | Pass/fail/warning checks |
| PublisherAgent | 3 | No | Gate 3 approved | Post to TikTok (or manual instructions) |
| MetricsAgent | 4 | No | Daily schedule | Performance metrics records |
| PerformanceStrategistAgent | 4 | Yes | Weekly schedule | Strategy directives |

---

*This document must be approved before Phase 1 coding begins. All agents reference the data model in `src/clips/db/models.py` and workflow states from `docs/requirements.md`.*
