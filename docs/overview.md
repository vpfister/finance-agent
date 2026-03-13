# Finance Agent – Architecture Overview

## Purpose

The finance agent is a benchmark harness that evaluates LLMs on their ability to research and answer complex financial questions. It drives a model through multi-turn tool-use loops until the model produces a final answer, which is then compared against a ground-truth benchmark on the Vals AI platform.

---

## High-Level Architecture

```
┌─────────────────────────────────────────────────────┐
│                    run_agent.py                      │
│  CLI entry-point / parallel question runner          │
│  - Parses CLI flags (model, tools, turns, …)         │
│  - Reads questions from args or a file               │
│  - Runs N questions concurrently via asyncio          │
│  - Writes results.json next to the agent logs        │
└────────────────────────┬────────────────────────────┘
                         │ calls
                         ▼
┌─────────────────────────────────────────────────────┐
│                    get_agent.py                      │
│  Agent factory                                       │
│  - Instantiates the LLM (via model-library)         │
│  - Selects & constructs the requested tools          │
│  - Configures turn limit and context-overflow hook   │
│  - Returns a model-library Agent ready to run        │
└────────────────────────┬────────────────────────────┘
                         │ returns
                         ▼
┌─────────────────────────────────────────────────────┐
│              model-library Agent (external)          │
│  Agentic loop                                        │
│  - Sends prompt + tool definitions to the LLM        │
│  - Receives tool-call requests from the model        │
│  - Dispatches to the matching Tool.execute()         │
│  - Repeats until SubmitFinalResult is called         │
│    or the turn/context limit is hit                  │
└────────────────────────┬────────────────────────────┘
                         │ dispatches to
                         ▼
┌─────────────────────────────────────────────────────┐
│                      tools.py                        │
│  Tool implementations (all async)                   │
│                                                      │
│  ┌─────────────────────────────────────────────┐    │
│  │ TavilyWebSearch ("web_search")               │    │
│  │  - Calls Tavily Search API                   │    │
│  │  - Validates & clamps date range             │    │
│  │  - Retries on HTTP 429                       │    │
│  └─────────────────────────────────────────────┘    │
│                                                      │
│  ┌─────────────────────────────────────────────┐    │
│  │ EDGARSearch ("edgar_search")                 │    │
│  │  - POSTs to https://api.sec-api.io/…         │    │
│  │  - Rotates SEC API keys via KeyRotator       │    │
│  │  - Retries on HTTP 429 / 503                 │    │
│  │  - Returns list of filing metadata dicts     │    │
│  └─────────────────────────────────────────────┘    │
│                                                      │
│  ┌─────────────────────────────────────────────┐    │
│  │ ParseHtmlPage ("parse_html_page")            │    │
│  │  - Fetches a URL with aiohttp                │    │
│  │  - Strips scripts/styles via BeautifulSoup   │    │
│  │  - Saves plain-text result into agent state  │    │
│  └─────────────────────────────────────────────┘    │
│                                                      │
│  ┌─────────────────────────────────────────────┐    │
│  │ RetrieveInformation ("retrieve_information") │    │
│  │  - Reads keys from the per-run agent state   │    │
│  │  - Substitutes {{key}} placeholders in the   │    │
│  │    user-supplied prompt                      │    │
│  │  - Sends the filled prompt to the LLM        │    │
│  └─────────────────────────────────────────────┘    │
│                                                      │
│  ┌─────────────────────────────────────────────┐    │
│  │ SubmitFinalResult ("submit_final_result")    │    │
│  │  - Signals the agent loop to stop            │    │
│  │  - Captures the model's final answer         │    │
│  └─────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────┘
```

---

## Module Reference

| Module | Responsibility |
|---|---|
| `run_agent.py` | CLI entry-point, parallel runner, result serialisation |
| `get_agent.py` | Tool selection and agent construction |
| `prompt.py` | System / instructions prompt template |
| `tools.py` | All `Tool` subclass implementations |
| `key_rotator.py` | Round-robin API key rotation with concurrency throttling |
| `exceptions.py` | `retry_http_errors` decorator (exponential back-off via `backoff`) |

---

## Request Lifecycle (single question)

1. `run_agent.py` formats the question into `INSTRUCTIONS_PROMPT` and calls `agent.run()`.
2. The model-library agent enters a loop: it queries the LLM, which may return one or more tool calls.
3. For each tool call the agent calls `Tool.execute(args, state, logger)`.
   `state` is a plain `dict` that persists for the lifetime of one question run; it is used by `ParseHtmlPage` and `RetrieveInformation` to share parsed document content.
4. Tool results are appended to the conversation history and the loop repeats.
5. When the model calls `submit_final_result`, the loop exits with `done=True`.
6. If the context window overflows, the `before_query` hook truncates the oldest messages and retries.

---

## Key Infrastructure

### API Key Rotation (`key_rotator.py`)

`KeyRotator` accepts a semicolon-separated list of keys (from an env var) and distributes requests round-robin across them. A semaphore caps total in-flight requests regardless of key count. The `EDGARSearch` tool uses this mechanism to avoid hitting per-key rate limits under parallel load.

### HTTP Retry (`exceptions.py`)

`retry_http_errors(*status_codes)` is a decorator factory that wraps an async function with exponential back-off (via the `backoff` library). It retries only on the specified HTTP status codes (currently 429 and/or 503 depending on the tool).

### Parallelism

`run_agent.py` runs multiple questions concurrently using `asyncio.Semaphore` to cap the number of simultaneously active agents (`--parallelism` flag). Each question gets an independent agent instance and an independent `state` dict.

---

## External Dependencies

| Dependency | Used for |
|---|---|
| `model-library` | LLM abstraction, `Agent` / `Tool` / `AgentResult` base classes |
| `aiohttp` | Async HTTP (EDGAR API, HTML page fetching) |
| `tavily-python` | Tavily web search client |
| `sec-api` | Listed as dependency; direct HTTP POST used instead of the SDK client |
| `beautifulsoup4` | HTML → plain-text conversion |
| `backoff` | Exponential retry logic |
| `tqdm` | Progress bar for parallel runs |

---

## Caching Opportunity: `edgar_search`

The `EDGARSearch` tool issues an authenticated POST to `https://api.sec-api.io/full-text-search` on every invocation. The parameters that fully determine a response are:

- `query` (search string)
- `startDate` / `endDate`
- `page`
- `formTypes` (optional list)
- `ciks` (optional list)

Because EDGAR filings are **immutable and append-only**, any query whose `endDate` is in the past will always return the same result set. This makes it a strong candidate for persistent caching — the same query issued across different benchmark runs (or different questions in the same run) will always hit the same remote data.

A cache key can be derived deterministically from the normalized request payload. Potential caching strategies are discussed separately.
