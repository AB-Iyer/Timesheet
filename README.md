# KALO Engage

Agentic marketing platform: unified customer data, AI agents that draft campaigns
and audiences, and cross-channel engagement over email, WhatsApp and SMS — built
entirely on open-source software with self-hosted Ollama.

This repository implements **Phase 1 (MVP)** of the
[Master Build Specification](docs/spec/index.html). Requirement IDs in the code
and tests (`FR-A3`, `AR-1`, `NFR-7`) refer to that document.

## What is built

| Module | Scope | Status |
| --- | --- | --- |
| **A — CDP** | Ingest (API/CSV/webhook), identity resolution, unified profile, computed traits, consent store | Built |
| **B — Segmentation** | Rule builder with AND/OR over attributes, traits, events and consent; count preview; suppression and exclusions | Built |
| **C — Journeys** | Visual-graph definition with validation, event triggers, waits, decision splits, cross-channel steps | Built |
| **D — Channels** | Email (SMTP/Postal), WhatsApp (Meta Cloud API), SMS (Jasmin), provider failover, bounce handling, idempotent sends | Built |
| **H — Analytics** | Campaign performance, engagement rates, last-touch attributed revenue | Built |
| **J — Governance** | RBAC, append-only audit log, approval workflow, public API | Built |
| **AR-1 / AR-2** | Segmentation Agent and Campaign Agent on self-hosted Ollama | Built |

Phases 2–4 (personalisation, loyalty, ad activation, conversational and
optimisation agents) are **not** built. The architecture accommodates them —
see "Where the next phases plug in" below.

## Two invariants

Everything else in the codebase is arrangeable. These two are not:

**1. Consent is enforced at send time.** No message reaches a provider without a
granted consent record for that channel and purpose. This is structural, not a
convention: `services/consent/gate.py` is the only place that can mint a
`SendClearance`, and `services/channels/dispatch.py` will not call an adapter
without one. Constructing a clearance directly raises.

```python
>>> gate.SendClearance(org_id=..., recipient="someone@example.com", ...)
RuntimeError: SendClearance may only be issued by services.consent.gate.clear_to_send
```

**2. Agent output requires human approval.** Agents run under a principal whose
role carries no `message:send` and no `approval:decide`. An agent can draft a
campaign, an audience and a journey; only a person can activate, approve and
launch them.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Local stack: Postgres, ClickHouse, Valkey, Ollama, MinIO, Temporal, Keycloak, Langfuse
docker compose -f infra/compose/docker-compose.yml up -d
docker compose -f infra/compose/docker-compose.yml exec ollama ollama pull llama3.1:8b

cp .env.example .env
alembic upgrade head

uvicorn apps.api.main:app --reload          # API on :8000, docs at /docs
python -m apps.api.worker --interval 10     # advances due journey steps
```

Running the tests needs none of that — they use in-memory SQLite, a console
channel adapter and a stubbed LLM:

```bash
pytest          # 190 tests
```

## Repository layout

Directories map to the specification's modules so requirement IDs trace to code.

```
apps/api/            FastAPI app, routers, journey worker
services/
  cdp/               Module A — ingest, identity resolution, profiles
  consent/           Consent store, suppression, the send-time gate
  segmentation/      Module B — rule language, compiler, segment lifecycle
  journeys/          Module C — graph definition, validation, executor
  channels/          Module D — adapters, provider registry, dispatch
  campaigns/         Campaign lifecycle and launch
  analytics/         Module H — performance and attribution
  governance/        Module J — approvals
agents/
  runtime/           Ollama client, model registry, credit metering
  guardrails/        Brand and safety checks on generated copy
  segmentation_agent/  AR-1
  campaign_agent/      AR-2
packages/
  schema/            Data model and Alembic migrations
  shared/            Config, database, auth/RBAC, audit, errors
infra/compose/       Local development stack
docs/spec/           The master build specification
tests/               Acceptance criteria from Section 08, as integration tests
```

## How a campaign gets made

```
prompt ──► AR-1 ──► draft segment ──► marketer confirms ──► active segment
goal ────► AR-2 ──► draft campaign + journey + copy ──► approval ──► launch
                                                                      │
                              ┌───────────────────────────────────────┘
                              ▼
                    journey step (send)
                              │
                    ┌─────────▼──────────┐
                    │  the consent gate  │  identity → suppression →
                    │  clear_to_send()   │  consent → frequency cap
                    └─────────┬──────────┘
                       clearance │ (or a recorded block)
                              ▼
                   dispatch → provider chain → Message + audit + meter
```

## Design notes

**Modular monolith** (decision D-5). One FastAPI process, with module boundaries
matching Section 08 so extracting a service later is a packaging change.

**Identity resolution** is deterministic in Phase 1: identifiers are normalised
(`Meera@Example.COM` and `98765 43210` both canonicalise), and profiles sharing
one are merged — oldest survives, children repoint, the losing id still resolves.
`services/cdp/identity.py:resolve` is the seam Splink plugs into for
probabilistic matching.

**Segment rules are data, not code.** A definition is JSON that the compiler
turns into SQL. This is what lets AR-1 propose an audience safely: an agent emits
a rule document, the compiler validates it, and a rule that does not compile is
rejected rather than surfacing as a wrong audience. Agents never write SQL.

**Journey state is durable.** Runs live in `journey_runs`, so the executor is
restartable and a crash mid-journey resumes. Send steps are keyed on
`(run, node)`, so re-advancing after a failure reuses the message rather than
sending a second one.

**Money is integer minor units** (paise) everywhere, so revenue arithmetic is
exact.

## Where the next phases plug in

| Later requirement | Seam that already exists |
| --- | --- |
| FR-B3 real-time segments | `segmentation.service.materialise` — replace the caller, not the write path |
| FR-C5 next-best-action | a new node type in `journeys/definition.py` + a handler in `_execute_node` |
| FR-E1 dynamic content | `channels/rendering.py` — placeholder resolution is already in the send path |
| AR-3 conversational agent | `inbound_messages` is populated by `/v1/webhooks/inbound` today |
| FR-H3 multi-touch attribution | replaces `analytics.queries.attribute_conversion`; reporting is unchanged |
| Temporal-hosted journeys | `_execute_node` functions are keyed on durable state already |
| ClickHouse analytics | analytics are written as aggregates, so the shapes port over |
| vLLM (D-3) | implement the `LLM` protocol in `agents/runtime/ollama.py` |

## Licensing

Every dependency is OSI-open. The Section 14 watch-list is respected: **Valkey**
not Redis, **OpenTofu** not Terraform, **OpenBao** not Vault, **OpenSearch** not
Elasticsearch, **Jitsu/Unomi** not RudderStack.

Licence cost is ₹0. Total cost is not — GPU compute, SMS carrier fees, WhatsApp
per-conversation charges and email deliverability are unavoidable regardless of
software choice. See Section 14 of the specification.
