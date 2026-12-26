# Fantasy Football Waiver Wire & Trade War Room

A multi-agent fantasy football GM assistant built with **ADK-Python (`google-adk`)**. It audits weekly rosters for injury, IR-eligibility, bye-week, and weather traps, evaluates multi-player trades with consolidation math, and enforces deterministic roster-legality guardrails plus a **single-use, payload-bound human-in-the-loop (HITL)** approval gate before any waiver claim or trade proposal is submitted.

> **Synthetic Data Notice:** `DATA_MODE=mock` (the default) runs strictly against fictional, local JSON fixtures in `data/` (10 fantasy teams, 151 synthetic players, 16 fictional franchises). No real user data, private league cookies, or hardcoded credentials are included. Approved moves stay in memory so committed fixtures are never mutated. An optional, strictly **read-only** `SleeperProvider` (`DATA_MODE=sleeper`) is also provided.

---

## Problem & Solution

**Problem:** Managing a fantasy football roster every week means cross-checking injury designations, IR-eligibility rules, bye weeks, game-day weather, FAAB budgets, positional limits, and trade fairness. Unchecked AI assistants frequently hallucinate values, recommend starting `IR`/`BYE` players, or execute irreversible drops.

**Solution:** The War Room splits responsibilities across a **Coordinator + Specialist** ADK architecture backed by strict Pydantic v2 tool schemas, two-tier model routing, deterministic policy checks, and a cryptographic-style HITL gate that the LLM cannot self-approve.

---

## Architecture

```mermaid
flowchart TD
    U["Manager (War Room UI / CLI / ADK Web)"] --> R["FastAPI (web/server.py) · WarRoomRunner / ADK App"]
    R --> P["ADK Plugins: TracingPlugin · RosterPolicyPlugin · MemoryConsolidationPlugin"]
    P --> C["war_room_coordinator (fast tier)"]

    C --> S["scout_agent (fast tier, read-only)"]
    C --> T["trade_agent (reasoning tier, read-only)"]
    C --> M["roster_agent (fast tier, HITL-gated)"]

    S --> LT["get_league_roster · get_waiver_pool · fetch_synthetic_injury_report · get_matchup_and_news"]
    T --> TT["calculate_trade_value · get_league_roster · fetch_synthetic_injury_report · get_matchup_and_news"]
    M --> MT["submit_waiver_claim · submit_trade_proposal"]

    MT --> POL["Roster-Legality Policy Checks"]
    POL --> HITL["HITLGate (payload-bound, single-use token)"]
    HITL -->|"Human approve"| PROV["FantasyDataProvider"]

    LT --> PROV
    TT --> PROV
    PROV --> MOCK["MockProvider (data/*.json, default)"]
    PROV --> SLP["SleeperProvider (read-only, optional)"]

    P --> MEM["SQLiteSessionStore + ContextCompactor + AsyncMemoryConsolidator"]
    P --> OBS["PII Redactor + JSON Intent/Outcome Logs + OpenTelemetry Spans"]
    SM["Google Cloud Secret Manager (env fallback)"] -.-> R
```

### Strategic Model Routing

| Agent / Component | Tier | Default Model | Override Env Var | Role |
|---|---|---|---|---|
| `war_room_coordinator` | Fast / low-cost | `gemini-3.5-flash-lite` | `WAR_ROOM_FAST_MODEL` | Intent routing & strategy cohesion (no mutation tools) |
| `scout_agent` | Fast / low-cost | `gemini-3.5-flash-lite` | `WAR_ROOM_FAST_MODEL` | Read-only roster audits, waivers, injuries, byes, weather |
| `trade_agent` | Reasoning | `gemini-3.8-flash` | `WAR_ROOM_REASONING_MODEL` | Trade valuation, 2-for-1 consolidation, counter-offers |
| `roster_agent` | Fast / low-cost | `gemini-3.5-flash-lite` | `WAR_ROOM_FAST_MODEL` | Sole agent with mutation tools; policy + HITL gated |
| `make_gemini_summarizer` | Fast / low-cost | `gemini-3.5-flash-lite` | `WAR_ROOM_FAST_MODEL` | Optional LLM history compaction (deterministic fallback) |

*(For frontier trade reasoning, set `WAR_ROOM_REASONING_MODEL=gemini-4-neon`.)*

### Why the HITL Gate Cannot Be Self-Approved

Instead of a boolean `human_confirmed` parameter that a model could set itself, `agent/guardrails/hitl.py` issues only a public `action_id` (e.g., `hitl_a1b2c3d4`) bound to the SHA-256 hash of the canonical action payload. When a human approves via `approve <action_id>` (in `WarRoomRunner`) or ADK's native `tool_context.request_confirmation` (`ADK_NATIVE_CONFIRMATION=true`), a single-use, expiring `tok_...` token is generated (only its SHA-256 digest is stored, and `tok_...` is scrubbed by `pii_redactor.py`). Forged tokens, tampered payloads (e.g., changing the FAAB bid), and replayed tokens are all rejected.

---

## Quickstart

### 1. Install dependencies (Python 3.11+)

```bash
git clone https://github.com/arjunsachar-1/fantasy-football-war-room.git
cd fantasy-football-war-room
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

*(With `uv`: `uv sync --extra dev`.)*

### 2. Configure credentials (Secret Manager recommended)

The primary path loads `GOOGLE_API_KEY` from **Google Cloud Secret Manager** into memory at startup via `infra/secrets.py` — no API key is ever written to disk.

```bash
gcloud auth login
gcloud auth application-default login
gcloud config set project YOUR_PROJECT_ID
gcloud auth application-default set-quota-project YOUR_PROJECT_ID
gcloud services enable secretmanager.googleapis.com

# Store your Google AI Studio key without saving it in shell history (zsh):
read -rs 'API_KEY?Paste GOOGLE_API_KEY: ' && echo
printf '%s' "$API_KEY" | gcloud secrets create GOOGLE_API_KEY \
  --data-file=- \
  --replication-policy="automatic"
unset API_KEY
```

Create a gitignored `.env` holding **only non-secret settings** (see `.env.example`):

```env
DATA_MODE=mock
GOOGLE_CLOUD_PROJECT=YOUR_PROJECT_ID
GOOGLE_GENAI_USE_VERTEXAI=FALSE
USE_SECRET_MANAGER=true
SECRET_MANAGER_API_KEY_NAME=GOOGLE_API_KEY
```

Verify Secret Manager resolution (prints only `True secret_manager`, never the key):

```bash
python -c 'from infra.secrets import load_runtime_config; c = load_runtime_config(); print(c.has_api_key, c.api_key_source)'
```

*(Local fallback without GCP: set `USE_SECRET_MANAGER=false` and export `GOOGLE_API_KEY` in your shell or gitignored `.env`. For Vertex AI, set `GOOGLE_GENAI_USE_VERTEXAI=TRUE`, `GOOGLE_CLOUD_PROJECT`, and `GOOGLE_CLOUD_LOCATION=global`.)*

### 3. Run the agent

**Custom War Room Web Dashboard** (recommended — full GM UI + AI Copilot, zero Node build step):

```bash
war-room-ui
# or: python -m web.server --port 8088
```

Open http://127.0.0.1:8088. Includes:
- **Overview:** KPI strip, live GM Action Briefing, Week 9 H2H matchup faceoff with win-probability bar, HITL approval queue, top clean waiver targets, and priority news.
- **Roster & Lineup:** 10-team switcher, **Projected / Safe Floor / High Ceiling** lineup optimizer, click-to-swap slots, floor–ceiling bars, Weeks 1–8 sparklines, and a **Weeks 9–17 Bye & Playoff SOS Heatmap**.
- **Waiver Wire & FAAB Lab:** League FAAB budget pacer, trap badges (`IR TRAP`, `BYE STASH`, `OUT · NO IR`, `SEVERE WX`), watchlist, and a claim modal with live roster-legality pre-checks.
- **Trade Center & Finder:** Auto-suggested rival trades (surplus-vs-need) and an interactive 1QB/2QB Trade Builder with a live fairness gauge and 2-for-1 consolidation math.
- **Rankings & League:** Tiered player rankings, 30-day risers/fallers, up-to-3-player **Start/Sit Compare**, standings, power rankings, and a 10-team positional-strength matrix.
- **News, Injury & Weather:** Week 9 slate & weather cards, filterable synthetic news wire, and IR-eligibility tracker.
- **AI War Room Copilot Drawer:** SSE-streamed multi-agent chat with live step pills, inline **HITL Approve/Reject** cards, **AgentOps** inspector (OpenTelemetry trace waterfalls + PII-redacted JSON `intent`/`outcome` logs), **GM DNA** persistent preferences, and `⌘K` quick search.
- **Hybrid Player Images:** 12 synthetic AI-generated studio portraits in `web/static/avatars/` for featured stars, paired with deterministic SVG jersey/crest avatars for all remaining players (plus optional Sleeper CDN fallback in `DATA_MODE=sleeper`).

**Interactive CLI** (supports `pending`, `approve <action_id>`, `reject <action_id>`, `prefs`, `exit`):

```bash
war-room
```

**Single query with OpenTelemetry console spans:**

```bash
war-room --otel-exporter console --query "Check my roster for any injuries or bye-week issues this week."
```

**ADK Developer Web UI** (chat, agent-transfer graph, Events, State, and Trace tabs):

```bash
ADK_NATIVE_CONFIRMATION=true adk web
```

Open http://127.0.0.1:8000 and select `agent`.

### Example Prompts

- `Check my roster for any injuries, bye-week traps, or severe weather issues this week.`
- `Should I pick up Andre Delgado (p_9002) as a Week 9 starting WR fill-in?`
- `Evaluate a trade where team_01 gives Darius Cole (p_0102) to team_02 for Bryce Donovan (p_0202).`
- `Submit a waiver claim to add Tyson Gallagher (p_9004) to start this week, dropping Trey Holloway (p_0110) for 18 FAAB.`

---

## Testing & Golden-Dataset Evaluation

The offline suite requires **no API key or network access** and runs in CI on every push and pull request:

```bash
# Lint
ruff check agent infra web evals tests

# Unit tests
pytest -v

# Deterministic golden-dataset regression harness (12 cases)
python evals/run_evals.py --mode offline --json-out /tmp/eval_report.json
```

To run end-to-end **live-LLM** evaluation cases through `WarRoomRunner` (requires configured Gemini credentials):

```bash
python evals/run_evals.py --mode live
# Or a single case:
python evals/run_evals.py --mode live --case gc_01_roster_audit_traps
```

---

## Infrastructure as Code (Terraform) & CI/CD

`infra/main.tf`, `infra/variables.tf`, and `infra/outputs.tf` provision:
- Required APIs (`secretmanager.googleapis.com`, `iam.googleapis.com`, and `run.googleapis.com` when enabled)
- Dedicated runtime service account (`war-room-agent-sa`)
- `GOOGLE_API_KEY` Secret Manager **container only** (secret values are added out-of-band and never stored in Terraform state)
- Secret-scoped `roles/secretmanager.secretAccessor` IAM binding (least privilege, not project-wide)
- Optional, IAM-authenticated Cloud Run v2 service (`enable_cloud_run = true`) injecting the secret via `secret_key_ref`

```bash
cd infra
terraform init -backend=false
terraform fmt -check
terraform validate

# If GOOGLE_API_KEY already exists in your project, import it before applying:
# terraform import -var="project_id=YOUR_PROJECT_ID" \
#   google_secret_manager_secret.google_api_key \
#   projects/YOUR_PROJECT_ID/secrets/GOOGLE_API_KEY
```

GitHub Actions (`.github/workflows/ci.yml`) runs Ruff linting, `pytest`, the offline golden-dataset eval (uploading `golden-eval-report`), a tracked-secret hygiene scan, and `terraform fmt -check` / `terraform validate`.

---

## Optional Read-Only Sleeper Mode

To inspect a public Sleeper league without modifying anything:

```env
DATA_MODE=sleeper
SLEEPER_LEAGUE_ID=your_public_league_id
```

`SleeperProvider` is strictly read-only: any call to `record_waiver_claim` or `record_trade_proposal` raises `ReadOnlyProviderError` with a guided `recovery_hint`, and `SLEEPER_LEAGUE_ID` is automatically registered with `pii_redactor.py`.

---

## Architecture & Capability Map

| Category | Key Evidence |
|---|---|
| **Tool & Interface Design** | Strict Pydantic v2 `ConfigDict(extra="forbid")` contracts (`agent/tools/schemas.py`), descriptive docstrings, structured `error_code` + `error_message` + `recovery_hint` returns (`agent/tools/league_tools.py`, `agent/tools/trade_tools.py`), and `MockProvider` / read-only `SleeperProvider` (`agent/tools/providers.py`). |
| **Context & Memory** | Constitution-style prompts (`agent/prompts.py`), persistent SQLite session/preference store (`agent/memory/session_store.py`), sliding-window + ADK `EventsCompactionConfig` compaction (`agent/memory/compaction.py`), and non-blocking `asyncio.Task` consolidation (`agent/memory/async_memory.py`). |
| **Orchestration & Logic** | Coordinator + 3 specialist sub-agents with least-privilege tools and two-tier model routing (`agent/agent.py`, `agent/sub_agents/`), deterministic roster-legality & self-eval plugin (`agent/guardrails/policy_plugin.py`), and single-use payload-bound HITL gate (`agent/guardrails/hitl.py`). |
| **Observability & Tracing** | Structured single-line JSON `intent` / `outcome` logs with `correlation_id` and trace IDs (`agent/observability/logger.py`), OpenTelemetry spans & `TracingPlugin` (`agent/observability/tracing.py`), and PII/secret/league-ID scrubbing including `AIza…` and `AQ.…` keys (`agent/observability/pii_redactor.py`). |
| **Infrastructure & CI/CD** | 12-case golden dataset & offline/live harness (`evals/golden_dataset.json`, `evals/run_evals.py`), `pytest` suite (`tests/`), Terraform IaC (`infra/main.tf`, `infra/variables.tf`, `infra/outputs.tf`), Secret Manager loader (`infra/secrets.py`), and GitHub Actions CI (`.github/workflows/ci.yml`). |

---

## Repository Layout

```text
.
├── .env.example
├── .github/workflows/ci.yml
├── .gitignore
├── README.md
├── SPEC.md
├── pyproject.toml
├── agent/
│   ├── __init__.py
│   ├── agent.py
│   ├── prompts.py
│   ├── sub_agents/      # scout_agent.py, trade_agent.py, roster_agent.py
│   ├── tools/           # schemas.py, providers.py, league_tools.py, trade_tools.py
│   ├── memory/          # session_store.py, compaction.py, async_memory.py
│   ├── guardrails/      # policy_plugin.py, hitl.py
│   └── observability/   # logger.py, tracing.py, pii_redactor.py
├── data/                # mock_league.json, mock_injuries.json, mock_waiver_pool.json, mock_insights.json
├── evals/               # golden_dataset.json, run_evals.py
├── infra/               # main.tf, variables.tf, outputs.tf, secrets.py
├── tests/               # pytest unit, wiring, and FastAPI UI tests
└── web/                 # FastAPI server (server.py) + modular HTML/CSS/JS SPA & avatars
```

## License

MIT
