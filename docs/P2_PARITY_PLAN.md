# P2 parity plan — picking the best of Hermes, OpenClaw and Muse

This is the working plan for the P2 items from the 2 Dec VPS audit. P0/P1
items (task discipline, live schedule fire, scheduled delivery, retention) are
tracked separately; this plan covers the remaining quality gaps.

## Principles

1. **Visible work beats silent work.** If LEO loads a skill, changes a file or
   remembers something, the operator can see it happened.
2. **The owner's live chat is the gate.** Unattended/scheduled/delegated work
   keeps strict rules; a direct owner turn should not be forced through the
   same ceremony.
3. **Bounded state.** Every append-only table needs a retention policy, or the
   database becomes the product.
4. **Tools should forgive the model's vocabulary.** A guessed alias must not
   waste a turn or an approval.

## Workstreams

### 1. Skills

| Item | Reference | Status |
|---|---|---|
| Mandatory load/follow wording | Hermes `## Skills` prompt | Done (#141) |
| Visible `skill.recommended` event + progress step | Hermes `skill_view` card | Done (#141) |
| Learned workflows match by observed tool scope | Hermes skill index | Done (#141) |
| Announce each read in the asking chat | Hermes | Open (#147) |
| Import curated Hermes `SKILL.md` packages with provenance/scan | Hermes skills dir | Planned |
| Never drop skills from the prompt index | Hermes names-only fallback | Done (#141) |

**Next:** a `leo skills import-dir <path>` command that validates/scan each
`SKILL.md`, skips duplicates and secrets, and records `origin.imported_from`.
Run it on the VPS `hermes-skills/` (35 packages) after review.

### 2. Memory and standing instructions

| Item | Reference | Status |
|---|---|---|
| Scoped recall + corrections | Muse | Done (#132) |
| Standing-instruction store and precedence | Muse | Done (#132) |
| Import existing `USER.md`/`MEMORY.md` directives into standing instructions | Muse | Open (#154) |
| Recall with proof (date/source/confidence) | Muse | Done (#132) |

**Next:** `leo memory import-identity` reads directive lines (`Always`,
`Never`, `Prefer`, `Remember`) from the identity files, dedupes against the
store, and writes standing instructions with `source="identity-import"`.
Explicit command, not a silent startup rewrite.

### 3. Tool reliability

| Item | Reference | Status |
|---|---|---|
| Shell/terminal accept `max_output_tokens` / `max_bytes` / `timeout_seconds` aliases | Hermes tool schemas | This PR |
| Read-before-patch / diff helper with clearer drift errors | Hermes `patch` | Planned |
| `config_get` argument aliases and YAML-path errors | OpenClaw config UX | Planned |
| Browser readiness check in `leo doctor` + install path | OpenClaw doctor | Planned |
| Background process tool (`process_start/status/log/stop`) | Hermes `process_manage` | Done |
| A real restart/service tool for the owner | OpenClaw daemon UX | Planned |

**This PR:** the shell aliases alone remove the 77 observed
`unknown field max_output_tokens/max_bytes` failures.

### 4. Cost and context

| Item | Reference | Status |
|---|---|---|
| Event/delivery/task retention | Prior agent state compaction | Done (#149) |
| Cap old tool output in durable history | Prior agent context pruning | Done (#149) |
| Tune live history budget and compaction trigger | Hermes compaction | Planned |
| Measure per-turn tool-spec and memory tokens | OpenClaw usage panel | Done |

**Done:** each turn's assembled request is broken down by part (system
prompt, tool specs, memory, skills index, history, user message) as an
explicit characters/4 ESTIMATE, persisted in `context_breakdowns` beside
`model_usage`, and surfaced by `leo model breakdown` and the
`context_breakdown` tool (mean/p95 per part). Provider tokenizer counts are
never claimed.

**Next:** after retention, measure a week of `model_usage` before/after a
lower `context` history budget. Do not lower blind; the VPS averages ~47k
input tokens per call.

### 5. Operations and deployment

| Item | Reference | Status |
|---|---|---|
| Clean `git pull` deploy, no local merge drift | OpenClaw | Planned |
| `leo doctor` covers browser/service/config state | OpenClaw doctor | Partly |
| Approval TTL/renewal for live owner chats | OpenClaw/Muse | Planned |
| Use one-command onboarding for new boxes | OpenClaw/Hermes | Done (#90) |

## Sequence

1. Land the three selected P0/P1 fixes: scheduled delivery, retention, shell
   aliases.
2. Import Hermes skills and migrate identity directives.
3. Add the doctor/browser and restart/config tools.
4. Add the background process tool.
5. Measure and tune context cost.

## Definition of done

- A scheduled job delivers a good answer even when strict evidence is absent.
- The database stops growing without bound and a retention run is observable.
- A model that guesses a tool alias still completes the call in one turn.
- Every loaded skill is visible in the chat that asked for it.
- `USER.md`/`MEMORY.md` directives appear in standing instructions.
- `leo doctor` tells the operator when browser, service or config is broken.
