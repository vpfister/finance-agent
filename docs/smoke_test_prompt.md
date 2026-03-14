# Smoke Test Session Prompt

Paste the contents of this file as the first message in a new Claude Code session.

---

## Context

We are on the `feature/edgar-cache` branch of `vpfister/finance-agent` (a fork of `vals-ai/finance-agent`).

The branch adds a two-tier cache for the `edgar_search` tool:
- **In-memory** cache: always active; deduplicates identical EDGAR queries within a single run (including across parallel agents).
- **Disk** cache: opt-in via `--cache-dir <path>`; persists results across runs.
- New CLI flag: `--cache-dir <path>`
- The cache is a process-scoped singleton shared across all parallel agents in a run.
- Key implementation details: atomic disk writes (`os.replace`), `BaseException` handling for `CancelledError`, disk errors demoted to warnings (never surface as request failures), corrupted files fall through to a fresh network fetch.

Relevant files:
- `finance_agent/cache.py` — `EDGARCache` class
- `finance_agent/tools.py` — `EDGARSearch` integration
- `finance_agent/get_agent.py` — cache wiring, `Parameters.cache_dir`
- `finance_agent/run_agent.py` — `--cache-dir` CLI flag
- `tests/test_edgar_cache.py` — unit tests
- `docs/cache_design.md` — design decisions and accepted trade-offs

## Goal

Run two smoke tests to verify the cache works end-to-end in this environment:
1. With a simple OSS model (no disk cache, to verify basic functionality)
2. With the internally-served vllm model (with disk cache, to verify the full stack)

---

## Setup

```bash
git checkout feature/edgar-cache
uv sync
source .venv/bin/activate
```

Ensure `.env` contains at minimum:
```
SEC_EDGAR_API_KEY=<your_key>
TAVILY_API_KEY=<your_key>
# plus the relevant LLM API key(s) below
```

---

## Smoke test 1 — OSS model, no disk cache

Pick any model available in the model-library registry. A small, fast model is fine since
we are testing the cache plumbing, not answer quality. Check available models with:

```bash
make browse-models   # from the model-library repo, or consult config/all_models.json
```

Run the same question twice back-to-back:

```bash
# First run — cold cache (will hit the EDGAR API)
finance-agent \
  --model <oss-model-name> \
  --questions "What form type did Apple file with the SEC in January 2023?" \
  --max-turns 5

# Second run — warm cache (should NOT hit the EDGAR API)
finance-agent \
  --model <oss-model-name> \
  --questions "What form type did Apple file with the SEC in January 2023?" \
  --max-turns 5
```

**What to check:**
- Both runs produce a result without errors.
- The second run completes noticeably faster (no EDGAR API round-trip).
- Logs show tool calls to `edgar_search` in run 1; the same calls in run 2 return immediately.

---

## Smoke test 2 — vllm model, with disk cache

The vllm server exposes an OpenAI-compatible endpoint. The model-library OpenAI provider
respects the standard `OPENAI_BASE_URL` environment variable. Add to `.env`:

```
OPENAI_BASE_URL=http://<vllm-host>:<port>/v1
OPENAI_API_KEY=<token-or-placeholder>   # vllm often accepts any non-empty string
```

The model name must be prefixed with `openai/` and match the name under which the model
was loaded in vllm (check with `curl $OPENAI_BASE_URL/models`):

```bash
curl http://<vllm-host>:<port>/v1/models | python3 -m json.tool
```

> **Note:** `get_registry_model` looks up the model in the model-library registry. If your
> vllm model is not registered there, you may need to use `get_raw_model` instead, or
> register a minimal entry. Investigate on the target environment and adjust accordingly.

Run with disk cache enabled:

```bash
CACHE_DIR=./edgar_cache

# First run — cold, will fetch from EDGAR API and write to disk
finance-agent \
  --model openai/<vllm-model-name> \
  --questions "What 10-K filings did Tesla submit in 2022?" \
  --max-turns 5 \
  --cache-dir "$CACHE_DIR"

# Inspect what was written
find "$CACHE_DIR" -name "*.json" | head -5

# Second run — cache hit, no EDGAR API call
finance-agent \
  --model openai/<vllm-model-name> \
  --questions "What 10-K filings did Tesla submit in 2022?" \
  --max-turns 5 \
  --cache-dir "$CACHE_DIR"
```

**What to check:**
- After run 1, `$CACHE_DIR` contains `.json` files (one per unique EDGAR query).
- Run 2 produces the same answer without writing new cache files.
- No `.tmp` files are left behind.
- Logs show no EDGAR API calls in run 2.

---

## If something goes wrong

- **`Model not found in registry`**: the model string is not in model-library's registry.
  Try `get_raw_model` as a workaround, or check the registry JSON.
- **EDGAR API errors**: verify `SEC_EDGAR_API_KEY` is set and valid.
- **Cache not being used**: check that `--cache-dir` path is writable and that the same
  question text is used verbatim across runs (the cache key is derived from the query
  after normalisation — lowercase, stripped).
- **vllm connection refused**: confirm `OPENAI_BASE_URL` points to the right host/port
  and the vllm server is running.
