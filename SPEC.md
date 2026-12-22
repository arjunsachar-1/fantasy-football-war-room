# Design Spec: Fantasy Football Waiver Wire & Trade War Room

**Repo:** `arjunsachar-1/fantasy-football-war-room` (public, root-level project)
**Framework:** ADK-Python (`google-adk`)
**Goal:** Build a multi-agent Fantasy Football Waiver Wire & Trade War Room using strictly synthetic/mock data by default (with an optional read-only Sleeper API adapter) that satisfies all 5 categories (95 pts) of the AI in 5 Days Assessment Agent rubric.

## 1. Non-Negotiable Constraints
- **Synthetic by default:** `DATA_MODE=mock` reads from local `data/*.json`. Never commit real credentials, private league cookies, or Google-internal data/URLs.
- **Root-level clonable repo:** Keep `pyproject.toml`, `README.md`, `agent/`, `data/`, `evals/`, and `infra/` at the repository root.
- **Secrets:** Load `GOOGLE_API_KEY` and `GOOGLE_CLOUD_PROJECT` via `infra/secrets.py` (Google Cloud Secret Manager with local `.env` fallback). Commit `.env.example`, ignore `.env`.

## 2. Folder Structure
```text
.
├── .env.example
├── .gitignore
├── pyproject.toml
├── README.md
├── agent/
│   ├── __init__.py
│   ├── agent.py                 # Root Coordinator agent + runner entrypoint
│   ├── prompts.py               # Constitution-style system instructions
│   ├── sub_agents/
│   │   ├── scout_agent.py       # gemini-2.5-flash: roster, injuries, weather, bye-weeks
│   │   ├── trade_agent.py       # gemini-2.5-pro: trade valuation & positional strategy
│   │   └── roster_agent.py      # gemini-2.5-flash + HITL confirmation gate
│   ├── tools/
│   │   ├── schemas.py           # Strict Pydantic v2 input/output schemas (extra="forbid")
│   │   ├── providers.py         # Data provider interface: MockProvider (default) + SleeperProvider (read-only)
│   │   ├── league_tools.py      # get_league_roster, fetch_synthetic_injury_report, submit_waiver_claim
│   │   └── trade_tools.py       # calculate_trade_value, submit_trade_proposal
│   ├── memory/
│   │   ├── session_store.py     # Persistent SQLite session/preference store
│   │   ├── compaction.py        # Sliding-window + summarization context compaction
│   │   └── async_memory.py      # Non-blocking asyncio.create_task memory consolidation
│   ├── guardrails/
│   │   ├── policy_plugin.py     # Self-eval & roster-legality policy checks (block illegal drops/IR errors)
│   │   └── hitl.py              # Explicit human-in-the-loop pause before state-changing actions
│   └── observability/
│       ├── logger.py            # Structured JSON logger (intent before exec, outcome after)
│       ├── tracing.py           # OpenTelemetry spans linking query -> sub-agents -> tools
│       └── pii_redactor.py      # Scrub emails, phone numbers, tokens, league IDs before logging/storage
├── data/
│   ├── mock_league.json         # Synthetic 10-team league + user roster
│   ├── mock_injuries.json       # Synthetic injury designations & weather risks
│   └── mock_waiver_pool.json    # Available waiver players + DynastyProcess-style trade values
├── evals/
│   ├── golden_dataset.json      # 6+ test cases (IR trap, bye-week trap, lopsided trade, HITL gate, invalid ID)
│   └── run_evals.py             # Automated regression harness printing pass/fail summary
└── infra/
    ├── main.tf                  # Terraform: Secret Manager secret, IAM binding, service account
    ├── variables.tf
    └── secrets.py               # Secret Manager client with local env fallback
