# Dellivery NDR Rescue

Project initialization for a WhatsApp-style NDR rescue application. This is
not yet a working delivery or messaging system.

## What exists

- FastAPI backend with `GET /health`. This reports only that the application
  process is running; it does not check the TMS, an LLM or a database.
- A read-only TMS client with authentication, timeouts, retries and a
  per-key rate limiter; tested with mocked HTTP responses only.
- React, Vite, TypeScript and Tailwind CSS frontend with an initialization page.
- Backend tests for the health endpoint and TMS client.

The TMS sandbox is intended to be the source of truth for NDR and shipment
data. Polling, webhook ingestion, write-back, chatbot, database and evaluator
endpoints have not been implemented. The pilot dataset
must remain separate from the application and is for development and offline
evaluation only. There is no mock fallback.

The evaluator request and response contracts are recorded in
`docs/discovery.md`; evaluator endpoints are not implemented.

## Prerequisites

- Python 3.11 or newer, with a virtual environment.
- Node.js 20.19.x or Node.js 22.12+ as required by Vite, and npm.

The following commands are for PowerShell, from the project root. If script
execution blocks `npm`, use `npm.cmd` as shown.

## Backend

```powershell
py -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
& .\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --reload
```

In another terminal:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
& .\.venv\Scripts\python.exe -m pytest
```

## Frontend

```powershell
Set-Location frontend
npm.cmd install
npm.cmd run dev
```

To type-check and create a production frontend bundle, run
`npm.cmd run build` in `frontend`. This produces a frontend bundle only;
it does not make the application production-ready.

## Configuration and sensitive data

`.env.example` documents the TMS client's environment variables. Export them
in the process environment; the client does not load `.env` automatically.
Never commit a real `.env`, API
key, customer record, database, or pilot pack. Do not paste credentials into
logs or issue reports. `.gitignore` covers the usual local paths, but review
any files before sharing or committing them.

## TMS client implementation notes

`TMSConfig.from_env()` requires `TMS_BASE_URL` (HTTPS) and `TMS_API_KEY`.
Connection timeout, request timeout and maximum attempts can be configured
with the variables in `.env.example`. The request timeout applies to HTTPX
read, write and pool operations; it is not an overall deadline.
`TMS_MAX_RETRY_WAIT_SECONDS` defaults to 60 and accepts values greater than
zero up to 3600 seconds. It caps each retry backoff or server cooldown wait,
not the overall request duration or the separate rolling-window rate-limit
wait. When `Retry-After` exceeds the maximum, the call fails without retrying
early, and the per-key cooldown remains in force. Extremely large cooldowns
may therefore keep that key blocked for the lifetime of the process.
`TMSClient` is a synchronous context manager: reuse it and close it when
finished. It exposes `get_ndr_page`,
`iter_ndr_pages` and `get_shipment`; results are opaque decoded JSON. It
does not retry non-transient HTTP errors or silently substitute local data.

The official documentation states that `next_page` is null at the end but
does not specify its location, non-null type or the NDR/shipment envelopes.
`iter_ndr_pages` therefore requires a caller-supplied parser that maps an
opaque response to the next integer request page or `None`. The unit tests'
top-level numeric `next_page` is a **synthetic assumption**, not a verified
API schema; verify and supply the correct parser before live pagination.
The client has not been tested against the live sandbox.

### Sandbox tenant setup status

`backend/scripts/create_sandbox_tenant.py` currently exits in fail-closed
mode. It does not create a tenant, send an API request, read `.env`, or save
an API key. Secure manual configuration requires a separately reviewed
process. The backend requires environment variables to be exported; it does
not automatically load `.env`.

The read-only TMS client is implemented and tested with mocked responses
only. Neither the client nor tenant creation has been verified against the
live sandbox; tenant-creation authentication and the response schema remain
undocumented.

All client instances in one process share a rolling 30-requests-per-minute
limiter per key, including retries, and share 429 cooldowns. This does not
coordinate multiple processes, machines, restarts or other applications using
the same key; shared cross-process rate limiting is required before such use.
During TMS requests, the client suppresses HTTPX and known HTTPcore transport
loggers in the current execution context to avoid exposing URLs and headers.
Other loggers, custom transports, APM instrumentation and error reporters must
also avoid recording request data, exception locals, keys and PII; library
logging behaviour should be reviewed when dependencies are updated.

This scaffold is not production-ready. Authentication, authorization, privacy
controls, persistence, observability and deployment hardening remain future
work. The sandbox API has not been tested with credentials.
