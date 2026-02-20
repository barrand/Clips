# Clips

Semi-autonomous TikTok content pipeline with human checkpoints.

## Setup

```bash
# Clone and enter the project
cd Clips

# Create virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -e ".[dev]"

# Copy env template and fill in your keys
cp .env.example .env
# Edit .env with your real Telegram bot token, chat ID, and Google Gemini API key

# Initialize database and verify setup
clips
```

## Architecture

- **IdeaScoutAgent** — generates ranked content concepts
- **ScriptAgent** — writes scripts with hooks, captions, shot lists
- **ClipAssemblyAgent** — cuts and transforms video clips
- **QualityPolicyAgent** — technical and policy checks
- **ApprovalOrchestrator** — Telegram-based human review
- **PublisherAgent** — posts to TikTok (dry-run first)
- **MetricsAgent** — ingests platform performance data
- **PerformanceStrategistAgent** — steers future content strategy

## Human Checkpoints

1. **Gate 1 (Script)** — approve/reject each script candidate
2. **Gate 2 (Preview)** — approve assembled video preview
3. **Gate 3 (Pre-Publish)** — approve final asset before posting
4. **Gate 4 (Strategy, weekly)** — approve major content direction shifts
