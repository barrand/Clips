# Clips System: Product and Workflow Requirements

**Version:** 1.0  
**Last Updated:** 2025-02-17  
**Status:** Draft

---

## 1. Overview

### 1.1 Purpose

Clips is a semi-autonomous content pipeline for short-form video production. It generates, assembles, and publishes TikTok content through a series of AI-driven agents and mandatory human approval gates. The system maintains a backlog of approved scripts and produces clips at a controlled cadence while enforcing content policy and legal review.

### 1.2 Scope

- **In scope:** End-to-end pipeline from idea generation through posting; human-in-the-loop approvals via Telegram; metrics ingestion and strategy feedback; macOS daemon scheduling.
- **Out of scope (MVP):** TikTok API integration (manual posting); Slack or web approval portals; multi-platform publishing; automated legal review.

### 1.3 Locked-In Decisions

| Decision Area | Choice | Rationale |
|---------------|--------|-----------|
| Platform | TikTok first | Primary target; manual posting initially, API integration later |
| LLM | Google Gemini (gemini-2.0-flash default) | Quality, cost-effective, existing paid account |
| Language | Python 3.12+ | Modern typing, performance, ecosystem |
| State/DB | SQLite via SQLAlchemy | Single-machine, portable, sufficient for MVP |
| Scheduler | APScheduler (persistent SQLite job store) | Cron-like scheduling with job persistence |
| Media | FFmpeg + moviepy + pysubs2 | Industry-standard video processing and subtitles |
| Approvals (MVP) | Telegram bot | Low friction, mobile-friendly; Slack + web portal later |
| Script cadence | Backlog-driven, target 5 approved scripts in queue | Buffer for steady production |
| Batch size | 5 candidates per generation cycle | Balance throughput vs. review load |
| Daily cap | 15 scripts/day max | Prevent runaway generation |
| Cooldown on rejection | Immediate re-generation | Keep pipeline moving |
| Content policy | Mixed sources, mandatory manual legal/risk review | Compliance and safety |
| Human gates | 3 mandatory + 1 optional weekly strategy gate | Script, preview, pre-publish; strategy steering |
| Runtime | macOS (MacBook Pro), daemon/launchd for daily scheduling | Development and production environment |

---

## 2. Users

### 2.1 Primary Users

| Role | Description | Key Actions |
|------|-------------|-------------|
| Content Reviewer | Approves or rejects scripts, previews, and pre-publish assets via Telegram | Gate 1 (script), Gate 2 (preview), Gate 3 (pre-publish) |
| Strategy Owner | Reviews and approves weekly strategy shifts | Gate 4 (strategy, optional) |
| Legal/Risk Reviewer | Performs mandatory manual review before publish | Legal/risk sign-off |
| Operator | Runs the system, monitors logs, handles failures | Start/stop daemon, inspect DB, triage errors |

### 2.2 System Actors

| Actor | Description |
|-------|-------------|
| IdeaScoutAgent | Generates content ideas |
| ScriptAgent | Drafts scripts |
| ClipAssemblyAgent | Assembles video clips |
| QualityPolicyAgent | Runs technical and policy checks |
| ApprovalOrchestrator | Coordinates human approvals via Telegram |
| PublisherAgent | Schedules and posts to TikTok |
| MetricsAgent | Ingests platform performance data |
| PerformanceStrategistAgent | Produces strategy recommendations |

---

## 3. Functional Requirements

### 3.1 Workflow States

Content items progress through the following states. Transitions are recorded in `AuditEvent` for traceability.

| State | Description | Next Valid States |
|-------|-------------|-------------------|
| `idea_generated` | Idea created by IdeaScoutAgent | `script_drafted`, `failed` |
| `script_drafted` | Script written by ScriptAgent | `script_approved`, `script_rejected`, `failed` |
| `script_approved` | Gate 1 passed | `clips_assembled`, `failed` |
| `clips_assembled` | Video assembled by ClipAssemblyAgent | `preview_approved`, `failed` |
| `preview_approved` | Gate 2 passed | `legal_review_passed`, `failed` |
| `legal_review_passed` | Manual legal/risk review complete | `publish_scheduled`, `failed` |
| `publish_scheduled` | Ready for PublisherAgent | `posted`, `failed` |
| `posted` | Published to TikTok | Terminal |
| `script_rejected` | Gate 1 failed | `script_drafted` (re-generation) |
| `failed` | Error or policy violation | Terminal or manual recovery |

### 3.2 IdeaScoutAgent

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| IS-1 | Generate ranked content concepts from mixed sources (internal prompts, external feeds, trends) | Each idea has `idea_title`, `idea_concept`, `idea_source`, `idea_provenance` |
| IS-2 | Produce ideas that respect daily cap and backlog target | Never exceed 15 ideas/day; generation triggered when approved backlog &lt; 5 |
| IS-3 | Output ideas in a format consumable by ScriptAgent | Structured output (title, concept, source, provenance) stored on ContentItem |
| IS-4 | Use Gemini for idea generation | All LLM calls use Google Gemini API |

### 3.3 ScriptAgent

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| SC-1 | Draft scripts from approved ideas with hook, caption, shot list, hashtags | Each script has `script_body`, `script_hook`, `script_caption`, `script_shot_list`, `script_hashtags` |
| SC-2 | Generate up to 5 script candidates per cycle | Batch size configurable; default 5 |
| SC-3 | Incorporate strategy directives when present | `strategy_directives` JSON applied to Gemini prompt |
| SC-4 | Incorporate rejection feedback on re-generation | `rejection_reasons` passed to Gemini for revise flows |
| SC-5 | Use Gemini for script generation | All LLM calls use Google Gemini API |

### 3.4 ClipAssemblyAgent

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| CA-1 | Assemble video clips from source media per shot list | Output matches `script_shot_list`; uses FFmpeg and moviepy |
| CA-2 | Add subtitles using pysubs2 | Burned-in or soft subs per config |
| CA-3 | Produce preview and final render paths | `preview_path` and `final_render_path` populated |
| CA-4 | Store clip timeline and source references | `clip_timeline` (JSON) and `source_episodes` populated |
| CA-5 | Output TikTok-compatible format | Resolution, aspect ratio, duration within platform limits |

### 3.5 QualityPolicyAgent

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| QP-1 | Run technical checks on scripts (length, structure, completeness) | Reject or flag scripts that fail checks |
| QP-2 | Run policy checks (content safety, brand alignment) | Reject or flag content that violates policy |
| QP-3 | Block progression of failed items | Items failing policy remain in current state; `failed` if unrecoverable |
| QP-4 | Log policy decisions in audit trail | `AuditEvent` records policy pass/fail |

### 3.6 ApprovalOrchestrator

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| AO-1 | Send approval requests to Telegram chat | User receives script/preview/asset with approve/reject/revise options |
| AO-2 | Record decisions in ApprovalEvent | `gate`, `decision`, `decided_by`, `reason` stored |
| AO-3 | Transition content state on approval | `script_approved`, `preview_approved`, etc. per gate |
| AO-4 | On rejection at Gate 1, trigger immediate re-generation | Content returns to `script_drafted`; ScriptAgent re-runs with `rejection_reasons` |
| AO-5 | Support Gate 4 (strategy) as optional weekly gate | Strategy approval flow separate from content gates |
| AO-6 | Enforce gate order | Gate 2 only after Gate 1; Gate 3 only after Gate 2 |

### 3.7 PublisherAgent

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| PU-1 | Post to TikTok (manual initially) | In MVP: produce final asset and instructions; later: API integration |
| PU-2 | Transition to `posted` on successful publish | `platform_post_id`, `posted_at` populated |
| PU-3 | Support dry-run mode | No actual post; log what would be posted |
| PU-4 | Handle publish failures gracefully | Retry logic or manual retry path; `failed` state if unrecoverable |

### 3.8 MetricsAgent

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| ME-1 | Ingest platform performance data for posted content | `PerformanceMetric` records views, likes, shares, comments, avg_watch_time |
| ME-2 | Support manual and automated ingestion | MVP: manual or scheduled fetch; later: TikTok API |
| ME-3 | Associate metrics with ContentItem | `content_item_id` foreign key; `fetched_at` for freshness |

### 3.9 PerformanceStrategistAgent

| ID | Requirement | Acceptance Criteria |
|----|-------------|---------------------|
| PS-1 | Analyze performance metrics to produce strategy directives | `StrategyDirective` records topic, format_type, action, reasoning |
| PS-2 | Run on configurable schedule (e.g., weekly) | Directives dated; available for ScriptAgent |
| PS-3 | Gate 4 approves major strategy shifts | Optional human gate before applying directives broadly |

---

## 4. Non-Functional Requirements

### 4.1 Performance

| ID | Requirement | Target |
|----|-------------|--------|
| NFR-1 | Script generation cycle | Complete 5 candidates within 10 minutes |
| NFR-2 | Clip assembly | Single clip assembly within 5 minutes for typical length |
| NFR-3 | Telegram response handling | Process approval within 30 seconds of receipt |
| NFR-4 | Database operations | All queries under 100ms for typical loads |

### 4.2 Reliability

| ID | Requirement | Target |
|----|-------------|--------|
| NFR-5 | Job persistence | APScheduler jobs survive process restart |
| NFR-6 | Audit trail | Every state transition and approval recorded immutably |
| NFR-7 | Idempotency | Content operations use `idempotency_key` to prevent duplicates |

### 4.3 Security

| ID | Requirement | Target |
|----|-------------|--------|
| NFR-8 | Secrets | API keys, tokens in environment or `.env`; never committed |
| NFR-9 | Telegram auth | Only configured chat ID can approve |
| NFR-10 | Database | SQLite file permissions restrict access to owner |

### 4.4 Observability

| ID | Requirement | Target |
|----|-------------|--------|
| NFR-11 | Logging | Structured logs; configurable level (default INFO) |
| NFR-12 | Error reporting | Failures logged with context; `failed` state with details |
| NFR-13 | Daily stats | `DailyRunStats` tracks scripts generated/approved/rejected per day |

### 4.5 Maintainability

| ID | Requirement | Target |
|----|-------------|--------|
| NFR-14 | Python version | 3.12+ with type hints |
| NFR-15 | Dependencies | Pinned in pyproject.toml; reproducible install |
| NFR-16 | Configuration | Pydantic Settings; env vars override defaults |

---

## 5. Constraints

### 5.1 Technical Constraints

- **Runtime:** macOS only (MacBook Pro); launchd for daemon scheduling
- **Database:** SQLite; single writer; no distributed transactions
- **LLM:** Google Gemini only; no fallback models in MVP
- **Media:** FFmpeg, moviepy, pysubs2 must be installed and on PATH

### 5.2 Business Constraints

- **Content policy:** Mixed sources allowed; mandatory manual legal/risk review before publish
- **Daily cap:** 15 scripts/day hard limit; enforced via `DailyRunStats`
- **Backlog target:** 5 approved scripts; generation triggered when below target
- **Cooldown:** Rejection at Gate 1 triggers immediate re-generation; no artificial delay

### 5.3 Regulatory Constraints

- **Legal review:** Human must explicitly approve before `publish_scheduled`
- **Audit:** All approvals and state transitions must be traceable
- **Data retention:** Audit events and approval history retained per policy

---

## 6. Acceptance Criteria (System-Level)

### 6.1 Pipeline Throughput

- [ ] System generates up to 15 script candidates per day
- [ ] System maintains target of 5 approved scripts in backlog when inputs allow
- [ ] Rejected scripts trigger re-generation within same cycle
- [ ] At least 3 mandatory gates (script, preview, pre-publish) enforced in order

### 6.2 Human Gates

- [ ] Gate 1: Reviewer approves/rejects/revises script via Telegram
- [ ] Gate 2: Reviewer approves assembled preview via Telegram
- [ ] Gate 3: Reviewer approves final asset before publish via Telegram
- [ ] Gate 4: Optional weekly strategy approval
- [ ] Legal/risk reviewer performs manual review before publish

### 6.3 Content Quality

- [ ] QualityPolicyAgent blocks non-compliant content
- [ ] Rejection feedback flows to ScriptAgent for re-generation
- [ ] Strategy directives influence future script generation

### 6.4 Publishing

- [ ] MVP: Manual posting with clear instructions and final asset
- [ ] `posted` state set with `platform_post_id` and `posted_at`
- [ ] Dry-run mode available for testing

### 6.5 Feedback Loop

- [ ] MetricsAgent ingests performance data for posted content
- [ ] PerformanceStrategistAgent produces strategy directives
- [ ] Directives available to ScriptAgent for future cycles

### 6.6 Operations

- [ ] System runs as launchd daemon on macOS
- [ ] APScheduler persists jobs across restarts
- [ ] All state in SQLite; no external state stores required
- [ ] Logs and audit trail support debugging and compliance

---

## 7. Build Phases

### Phase 0: Foundation (Current)

**Goal:** Core infrastructure and data model.

**Deliverables:**
- SQLAlchemy models: ContentItem, ApprovalEvent, AuditEvent, DailyRunStats, PerformanceMetric, StrategyDirective
- Database initialization and migrations path
- Pydantic Settings (config.py) with env-based configuration
- Project structure: `src/clips/` with main entry point
- Basic CLI: `clips` command for init/verify

**Exit criteria:** `clips` runs without error; DB created; config loads from .env.

---

### Phase 1: Idea and Script Pipeline

**Goal:** IdeaScoutAgent and ScriptAgent operational; backlog-driven generation.

**Deliverables:**
- IdeaScoutAgent: Gemini-powered idea generation; mixed sources; output to ContentItem
- ScriptAgent: Gemini-powered script drafting; hook, caption, shot list, hashtags
- Backlog check: trigger generation when approved count &lt; 5
- Batch generation: 5 candidates per cycle
- Daily cap: enforce 15 scripts/day via DailyRunStats
- Rejection handling: pass rejection_reasons to ScriptAgent on re-generation
- Strategy directives: optional JSON input to ScriptAgent

**Exit criteria:** Ideas and scripts generated; daily cap enforced; rejection feedback applied.

---

### Phase 2: Clip Assembly and Quality

**Goal:** ClipAssemblyAgent and QualityPolicyAgent; preview production.

**Deliverables:**
- ClipAssemblyAgent: FFmpeg + moviepy + pysubs2; shot list to video; preview and final paths
- QualityPolicyAgent: technical and policy checks; block non-compliant content
- State transitions: idea_generated -> script_drafted -> script_approved -> clips_assembled
- Audit events: all transitions logged

**Exit criteria:** Scripts produce assembled clips; policy blocks bad content; audit trail complete.

---

### Phase 3: Approvals and Publishing

**Goal:** ApprovalOrchestrator (Telegram), legal gate, PublisherAgent.

**Deliverables:**
- ApprovalOrchestrator: Telegram bot for Gates 1, 2, 3; approve/reject/revise
- Gate ordering: enforce Gate 2 after Gate 1, Gate 3 after Gate 2
- Legal review: manual step before publish_scheduled
- PublisherAgent: manual posting flow; dry-run mode; transition to posted
- State flow: preview_approved -> legal_review_passed -> publish_scheduled -> posted

**Exit criteria:** Reviewer approves via Telegram at each gate; legal sign-off required; manual post produces posted state.

---

### Phase 4: Metrics and Strategy

**Goal:** MetricsAgent, PerformanceStrategistAgent, Gate 4, launchd daemon.

**Deliverables:**
- MetricsAgent: ingest performance data; populate PerformanceMetric
- PerformanceStrategistAgent: analyze metrics; produce StrategyDirective
- Gate 4: optional weekly strategy approval flow
- APScheduler: persistent SQLite job store; daily generation job
- launchd plist: daemon configuration for macOS
- Documentation: operator runbook, env setup, troubleshooting

**Exit criteria:** Metrics ingested; strategy directives produced; system runs unattended via launchd.

---

## Appendix A: Configuration Reference

| Variable | Default | Description |
|----------|---------|-------------|
| `GOOGLE_API_KEY` | (required) | Google Gemini API key |
| `GEMINI_MODEL` | `gemini-2.0-flash` | Gemini model to use |
| `TELEGRAM_BOT_TOKEN` | (required) | Telegram bot token |
| `TELEGRAM_CHAT_ID` | (required) | Chat ID for approvals |
| `DATABASE_URL` | `sqlite:///./clips.db` | SQLAlchemy connection string |
| `MEDIA_LIBRARY_PATH` | `./media_library` | Source media directory |
| `OUTPUT_PATH` | `./output` | Rendered clips output |
| `SCRIPT_BACKLOG_TARGET` | 5 | Target approved scripts in queue |
| `SCRIPT_BATCH_SIZE` | 5 | Candidates per generation cycle |
| `SCRIPT_DAILY_CAP` | 15 | Max scripts generated per day |
| `SCHEDULER_CHECK_INTERVAL_HOURS` | 2 | How often to check backlog/cap |
| `LOG_LEVEL` | INFO | Logging verbosity |

---

## Appendix B: Database Schema Summary

- **content_items:** Content pipeline state; all script/clip fields; status enum
- **approval_events:** Human decisions; gate, decision, reason, decided_by
- **audit_events:** Immutable state transition log
- **daily_run_stats:** Scripts generated/approved/rejected per day
- **performance_metrics:** Platform metrics per content item
- **strategy_directives:** PerformanceStrategistAgent recommendations

---

*End of document*
