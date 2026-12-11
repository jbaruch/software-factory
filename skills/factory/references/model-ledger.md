# Model ledger

Ranks every model in the host's native catalogs, as of 2026-12-11. The `FITS` table in `skills/factory/native_routes.py` turns each row into the description Jev reads. Update both together when a catalog adds a model or a release changes the ranking. Models a catalog no longer lists can stay here until the next review.

Scores come from vendor launch tables and third-party aggregators. Index versions and effort settings differ between sources, so compare scores only within one column. Use the rank and strengths, not the exact numbers, for decisions.

## Ranking

| Rank | Catalog model | Provider | Released | What's new | Key evidence | Strengths |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `gpt-6.3-astra` | Codex | 2026-12-11 | Native audio and video perception, 24-hour persistent mode | Tops 7 of 9 rows in OpenAI's table vs Opus 5.5, Fable 5.2, Gemini 4 Neon: Vals Index 71.7%, Terminal-Bench 4.1 67.3%, Vals Code Migration 89.6%, Terminal-Bench-Science 78.9%. AA Intelligence 64.0 | Professional work, agentic coding, code migration, research. Lowest cost per task at medium effort |
| 2 | `fable` (Claude Fable 5.2) | Claude | 2026-11 | Up to 30% faster than 5.1, fast mode, about 55% fewer safety blocks | AA Intelligence 64.8 (about 65, #1 independently), FrontierCode 48.8%, OSWorld 2.1 89.3%, Vals Index #1 before Astra (70.06%) | General intelligence, frontier agentic coding, computer use. Highest cost per task |
| 3 | `gpt-6.2-astra` | Codex | earlier | Superseded by 6.3 Astra | AA Intelligence about 62 | Complex coding |
| 4 | `opus` (Claude Opus 5.5) | Claude | 2026 | — | AA Intelligence 59.1, Terminal-Bench 4.1 65.8% (ties Fable), Vals Index 68.6% | Complex coding, knowledge work |
| 5 | `gpt-6.2-sol` | Codex | earlier | — | AA Intelligence about 57 | Fast everyday coding |
| 5 | `gpt-6-astra` | Codex | earlier | Superseded by 6.3 Astra | AA Intelligence about 57 | Complex coding |
| 6 | `sonnet` (Claude Sonnet 5.5) | Claude | 2026 | — | Near Opus on GDPval-AA (1844 vs 1846) and GPQA Diamond (92.4%) | Knowledge work and science reasoning at lower cost |
| 7 | `gemini-4-hydrogen-*` | Agy | 2026-11-12 | Gemini 4 family, Google's everyday default | AA Intelligence about 54 at xhigh, behind Neon (about 62) | Fast per task. Gemini 4 Neon is not in the Agy catalog |
| 8 | `gpt-6.1-terra` | Codex | earlier | — | AA Intelligence about 51 | Visual understanding, computer use |
| 9 | `grok-4.7` | Grok | 2026-09-21 | 500K-token context, Terminal-Bench 4.0 nearly doubled over 4.6 | AA Intelligence about 46, leads Fable 5.1 on EEBench and Harvey legal | Long context, legal and electronics tasks |
| 9 | `grok-4.7-build-fast` | Grok | 2026-09-21 | Same model, about 2x output speed, only in Grok Build and Cursor | As `grok-4.7` | Latency-sensitive coding |
| 10 | `haiku` (Claude Haiku 5.5) | Claude | 2026 | — | AA Intelligence about 43 | Fastest Claude for short, simple tasks |
| 11 | `gpt-6-luna` | Codex | earlier | — | — | Fast, affordable, easy tasks |
| Legacy | `gpt-6.1-sol`, `gpt-6-sol` | Codex | earlier | Superseded by `gpt-6.2-sol` | — | — |
| Legacy | `grok-4.6`, `grok-4.5` | Grok | earlier | Superseded by `grok-4.7` | AA Intelligence 44 for 4.6 | — |
| Legacy | `gpt-5.6-luna` | Codex | earlier | Superseded by `gpt-6-luna` | AA Intelligence about 24 | — |

## Sources

- OpenAI, [Introducing GPT-6.3 Astra](https://openai.com/index/introducing-gpt-6-3-astra/), and its comparison table supplied by the operator
- [VentureBeat on GPT-6.3 Astra](https://venturebeat.com/technology/openai-launches-gpt-6-3-astra-with-native-audio-video-perception-and-24-hour-persistent-mode)
- [VentureBeat on Claude Fable 5.2](https://venturebeat.com/technology/anthropic-releases-claude-fable-5-2-and-mythos-5-2-pairing-new-record-high-benchmarks-with-20-api-cost-reduction) and [Vals.ai Fable 5.2](https://www.vals.ai/models/anthropic_claude-fable-5-2)
- [OpenRouter: Opus vs Sonnet vs Haiku 5.5](https://openrouter.ai/blog/insights/claude-opus-vs-sonnet-vs-haiku/) and [tech-insider.org GDPval-AA figures](https://tech-insider.org/claude-opus-vs-sonnet-vs-haiku-5-5-2026/)
- [Artificial Analysis: Gemini 4 Neon vs Hydrogen](https://artificialanalysis.ai/models/comparisons/gemini-4-neon-vs-gemini-4-hydrogen)
- [xAI Grok 4.7 model card](https://media.x.ai/v1/website/card4p7-3a96f40b.pdf), [DataCamp on Grok 4.7](https://www.datacamp.com/blog/grok-4-7) and [aq.dev on the fast variant](https://aq.dev/guides/grok-4-7-for-coding-agents/)
- [aiverso AA Intelligence Index v5 table](https://aiverso.net/compare/artificial-analysis-intelligence-index-v5) for the older OpenAI models
