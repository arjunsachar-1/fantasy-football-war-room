# Design Spec: Fantasy Football Waiver Wire & Trade War Room

**Repo:** `arjunsachar-1/fantasy-football-war-room` (public, root-level project)
**Framework:** ADK-Python (`google-adk` 2.x)
**Goal:** Build a multi-agent Fantasy Football Waiver Wire & Trade War Room using strictly synthetic/mock data by default (with an optional read-only Sleeper API adapter) covering all five production AgentOps pillars: Tool & Interface Design, Context & Memory, Orchestration & Logic, Observability & Tracing, and Infrastructure & CI/CD.

## 1. Non-Negotiable Constraints
- **Synthetic by default:** `DATA_MODE=mock` reads from local `data/*.json` and keeps approved mutations strictly in memory. Never commit real credentials, private league cookies, real project IDs, or internal data/URLs.
- **Root-level clonable repo:** Keep `pyproject.toml`, `README.md`, `agent/`, `data/`, `evals/`, `tests/`, and `infra/` at the repository root.
- **Secrets:** Load `GOOGLE_API_KEY` and `GOOGLE_CLOUD_PROJECT` via `infra/secrets.py` (Google Cloud Secret Manager as the primary path, with local environment / `.env` fallback). Commit `.env.example`, ignore `.env` and `.env.*`.

## 2. Folder Structure
```text
.
├── .env.example
├── .github/
│   └── workflows/
│       └── ci.yml               # Ruff, pytest, offline golden evals, secret scan, Terraform validate
├── .gitignore
├── pyproject.toml
├── README.md
├── SPEC.md
├── agent/
│   ├── __init__.py              # Lazy PEP 562 exports for agent, app, root_agent
│   ├── agent.py                 # Root Coordinator agent, ADK App, WarRoomRunner, CLI entrypoint
│   ├── prompts.py               # Constitution-style system instructions
│   ├── sub_agents/
│   │   ├── scout_agent.py       # gemini-3.5-flash-lite (fast tier): roster, waivers, injuries, weather, byes
│   │   ├── trade_agent.py       # gemini-3.8-flash (reasoning tier): trade valuation & positional strategy
│   │   └── roster_agent.py      # gemini-3.5-flash-lite (fast tier) + policy & HITL confirmation gate
│   ├── tools/
│   │   ├── schemas.py           # Strict Pydantic v2 input/output schemas (extra="forbid")
│   │   ├── providers.py         # Data provider interface: MockProvider (default) + SleeperProvider (read-only)
│   │   ├── league_tools.py      # get_league_roster, get_waiver_pool, fetch_synthetic_injury_report, submit_waiver_claim
│   │   ├── insights_tools.py    # get_matchup_and_news (DvP, floor/ceiling, SOS, slate, news wire)
│   │   └── trade_tools.py       # calculate_trade_value, submit_trade_proposal
│   ├── memory/
│   │   ├── session_store.py     # Persistent SQLite session/preference/note store (PII-redacted)
│   │   ├── compaction.py        # Sliding-window + ADK EventsCompactionConfig summarization
│   │   └── async_memory.py      # Non-blocking asyncio.Task memory consolidation + ADK plugin
│   ├── guardrails/
│   │   ├── policy_plugin.py     # Deterministic roster-legality checks & response self-evaluation
│   │   └── hitl.py              # Single-use, payload-bound HITL gate (+ ADK native confirmation)
│   └── observability/
│       ├── logger.py            # Structured JSON logger (intent before exec, outcome after)
│       ├── tracing.py           # OpenTelemetry spans + TracingPlugin linking query -> sub-agents -> tools
│       └── pii_redactor.py      # Scrub emails, phones, tokens (AIza/AQ./JWT/tok_), and league IDs
├── data/
│   ├── mock_league.json         # Synthetic 10-team PPR league (135 rostered players)
│   ├── mock_injuries.json       # Synthetic Week 9 injury designations, bye teams & weather risks
│   ├── mock_waiver_pool.json    # 16 waiver players + DynastyProcess-style 1QB/2QB trade values
│   └── mock_insights.json       # 16 franchise identities, DvP, Wks 1-8 logs, SOS, H2H, news wire
├── evals/
│   ├── golden_dataset.json      # 12 golden regression cases (offline + optional live-LLM checks)
│   └── run_evals.py             # Automated regression harness (offline, live, both)
├── tests/                       # Focused pytest unit, wiring, and FastAPI UI tests
├── web/                         # FastAPI dashboard (server.py) + static HTML/CSS/JS SPA & avatars
└── infra/
    ├── main.tf                  # Terraform: APIs, service account, Secret Manager, IAM, optional Cloud Run v2
    ├── variables.tf             # Validated input variables (no default project_id)
    ├── outputs.tf               # Service account email, secret IDs, optional Cloud Run URI
    └── secrets.py               # Secret Manager client with in-process cache and local env fallback
```

## 3. Multi-Agent Orchestration & Model Routing
Models are split into two configurable tiers (`WAR_ROOM_FAST_MODEL` and `WAR_ROOM_REASONING_MODEL`), replacing deprecated `gemini-2.5-flash` / `gemini-2.5-pro`:

- **Root Coordinator (`war_room_coordinator`, `WAR_ROOM_FAST_MODEL`, default `gemini-3.5-flash-lite`):**
  - Runs inside ADK `App(name="agent")` with `TracingPlugin`, `RosterPolicyPlugin`, `MemoryConsolidationPlugin`, and `EventsCompactionConfig`.
  - Injects persistent user preferences/notes (`{user_memory_context?}`) from `SQLiteSessionStore`.
  - Holds **no** mutation tools; routes requests to specialists inside a correlated OpenTelemetry parent span.
- **Injury & Matchup Scout (`scout_agent`, fast tier, read-only):**
  - Calls `get_league_roster`, `get_waiver_pool`, and `fetch_synthetic_injury_report`.
  - Flags `OUT`/`IR`/`PUP` traps, IR eligibility (`IR`/`PUP` only), Week 9 byes, and `HIGH`/`SEVERE` weather.
- **Trade Valuation Agent (`trade_agent`, `WAR_ROOM_REASONING_MODEL`, default `gemini-3.8-flash`, read-only):**
  - Calls `calculate_trade_value`, `get_league_roster`, and `fetch_synthetic_injury_report`.
  - Evaluates raw and consolidation-adjusted values (replacement-level roster-spot adjustment + 10% stud premium), flags lopsided trades and post-trade roster legality, and proposes grounded counter-offers.
- **Roster Manager (`roster_agent`, fast tier, execution + HITL):**
  - The **only** agent granted `submit_waiver_claim` and `submit_trade_proposal`.
  - Enforces deterministic policy checks (`evaluate_waiver_claim_policy`, `evaluate_trade_proposal_policy`) and `HITLGate` before any state mutation.
  - Uses a **single-use, expiring, SHA-256 payload-bound `approval_token`** (rather than an LLM-settable boolean) issued only when a human approves via `approve <action_id>` in `WarRoomRunner`, or ADK's native `tool_context.request_confirmation` when `ADK_NATIVE_CONFIRMATION=true`.

## 4. Tool Contracts & Guided Error Handling
Every tool in `agent/tools/`:
- Uses a descriptive name and complete docstring explaining purpose and parameters.
- Validates inputs and outputs with strict Pydantic v2 models (`ConfigDict(extra="forbid", str_strip_whitespace=True)`).
- Catches expected failures (unknown team/player ID, invalid enum, illegal drop, insufficient FAAB, lopsided trade, read-only provider, missing/invalid approval) and returns structured dicts containing `error_code`, `error_message`, and `recovery_hint` instead of raising unhandled exceptions.

Tools:
1. `get_league_roster(team_id, include_all_teams, include_waiver_pool, position_filter, max_waiver_results)`
2. `get_waiver_pool(position, exclude_bye_week, exclude_ir_and_out, sort_by, limit)`
3. `fetch_synthetic_injury_report(player_ids, team_code, status_filter, include_weather, min_weather_risk)`
4. `calculate_trade_value(give_player_ids, receive_player_ids, team_id, partner_team_id, trade_format)`
5. `submit_waiver_claim(add_player_id, drop_player_id, team_id, faab_bid, target_slot, reason, approval_token)` — HITL-gated
6. `submit_trade_proposal(to_team_id, give_player_ids, receive_player_ids, from_team_id, message, acknowledge_lopsided, approval_token)` — HITL-gated
7. `get_matchup_and_news(player_ids, news_tag, include_slate, include_news, include_fantasy_matchup, news_limit)` — read-only

## 5. Verification & Build Sequence
1. Repo config (`pyproject.toml`, `.env.example`, `.gitignore`) and synthetic `data/mock_*.json`.
2. Observability (`agent/observability/`) and `infra/secrets.py`.
3. Strict schemas, providers, and tools (`agent/tools/`).
4. Memory/compaction (`agent/memory/`) and guardrails/HITL (`agent/guardrails/`).
5. Prompts, specialist sub-agents, and root coordinator (`agent/prompts.py`, `agent/sub_agents/`, `agent/agent.py`).
6. Golden-dataset evals (`evals/`), `pytest` suite (`tests/`), Terraform IaC (`infra/*.tf`), CI (`.github/workflows/ci.yml`), and `README.md`.
7. Local & CI verification:
   - `ruff check agent infra evals tests`
   - `pytest -v`
   - `python evals/run_evals.py --mode offline --fail-under 1.0`
   - `terraform fmt -check -recursive && terraform init -backend=false && terraform validate` (in `infra/`)
   - Secret-hygiene scan confirming `.env` is untracked and zero hardcoded credentials or internal URLs exist.
