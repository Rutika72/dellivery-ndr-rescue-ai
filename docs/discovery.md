# M1 Discovery: Dellivery NDR Rescue

## 1. Users

- **Dellivery operations team:** monitors failed deliveries, outcomes and pilot performance.
- **D2C brand operations managers:** care about returns, delivery performance and rescue costs.
- **Customers:** respond to failed-delivery notifications and choose a suitable resolution.
- **Human support agents:** review conversations, resolve exceptions and take over from the agent.

## 2. Current workflow

A failed delivery attempt generates a non-delivery report (NDR). The brief says a 40-person Gurugram desk calls customers from a spreadsheet, often after a courier has marked a shipment for return to origin (RTO). Wrong addresses, unavailable cash, unreachable or refusing customers and requested future delivery require different responses. Manual calls, language differences, late contact and unreliable TMS access slow resolution and increase return risk.

## 3. Success metrics

Proposed definitions use a specified cohort and reporting window; owners must agree on eligibility, final outcomes and attribution. Baselines below are client-reported, not independently verified.

- **NDR contact rate:** NDR shipments successfully contacted / eligible NDR shipments. Current manual reach is about **35%**; pilot aim: reach every NDR customer within **30 minutes** of the failed attempt. Define how chat contact is verified.
- **Customer response rate:** contacted NDR shipments with at least one customer reply / contacted NDR shipments. Baseline and target: unknown.
- **Reattempt success rate:** reattempted shipments ultimately delivered / reattempted shipments with known final outcomes. Baseline: unknown; four-week target: **above 70%**.
- **RTO rate:** pilot shipments returned to origin / eligible pilot shipments. Client baseline: **31%**; four-week target: **below 24%**. Confirm whether the business measures marked or completed returns.
- **Rescue rate:** NDR shipments delivered after an intervention / eligible NDR shipments. Baseline and target: unknown; association does not establish causation.
- **Average time to resolution:** mean time from failed attempt to recorded resolution for resolved NDR shipments; report unresolved cases separately. Baseline and average target: unknown. The brief's separate target is **median under two hours**.
- **Cost per rescued shipment:** total attributable pilot operating cost / shipments delivered after intervention. Baseline and target: unknown; finance requested an explanation if cost exceeds **INR 10**. Agree cost components and attribution.

## 4. Project scope

- Dynamically ingest authenticated TMS NDRs via pagination and polling, plus webhooks where available; retrieve current shipment details at conversation start. Write confirmed decisions back to the TMS.
- Provide a WhatsApp-style web chat and an AI orchestrator for English, Hindi, Hinglish and Tamil, including Hindi and Tamil scripts. Detect language, use detected or preferred language, retain preference per conversation, handle code-switching and language changes, and clarify low-confidence detection. Make languages configurable; additional languages are not yet supported.
- Collect structured delivery slots, corrected address, landmark and pincode; verify serviceability, support prepaid conversion, confirm outcomes and handle refusal. Reattempt dates follow the sandbox's IST, slot and Sunday rules.
- Provide an operations dashboard with live shipment list, filters, conversation view, human takeover, metrics and a per-shipment timeline.
- Mask PII in LLM prompts and logs; never promise refunds, discounts or free delivery. STOP opts out and ends further messages. Send at most one reminder after no reply, then apply configurable follow-up or closure policy. Close abuse politely and redirect off-topic requests.

## 5. Non-scope

Initial pilot excludes real WhatsApp provider integration, additional languages until implemented and tested, replacing the TMS with SQLite or sample data, and claiming production readiness. Sample NDRs are for development, testing and demos; labelled conversations are for offline evaluation only. Never silently fall back to mock data.

## 6. Risks and mitigations

- **TMS downtime or 500s:** bounded retries with exponential backoff; surface failure and preserve pending work.
- **30 requests/minute per key:** shared per-key limiter; respect `Retry-After` and prioritise time-sensitive work.
- **Pagination failures / lost webhooks:** checkpoint and retry pages; poll to reconcile missed events and deduplicate ingestion.
- **Duplicate writes / lost write responses:** persist and reuse idempotency keys; reconcile uncertain outcomes with the TMS before claiming success or retrying as a new action. Confirm idempotency semantics with authenticated tests.
- **Incorrect AI decisions / language errors:** validate structured actions and confidence, seek clarification or human review, and test all four languages.
- **PII exposure:** minimise and mask PII before model calls and logs; restrict access and protect stored data.
- **Abuse or off-topic messages:** close abuse politely; redirect or hand over when appropriate.
- **No reply:** send at most one reminder, then mark the conversation as awaiting human follow-up or closed according to configurable business policy; timing remains to be agreed. Automatic human handover is not mandatory.
- **Invalid or unserviceable pincodes:** validate format and check TMS serviceability before address write-back; ask for correction or hand over.

## 7. Technical architecture

**Intended flow:** TMS Sandbox API -> FastAPI backend -> NDR ingestion -> AI agent orchestrator -> customer chat interface; confirmed decisions -> TMS write-back; operations dashboard observes the timeline and supports takeover. React + Vite provides the frontend. SQLite stores application state, conversations and audit events, while the TMS remains authoritative for current shipment and NDR information.

**Evaluator API contracts:** Preserve the challenge brief's exact request and response shapes (keys shown without values):

- `POST /api/eval/conversations`: request `{"awb", "tms_api_key"}`; response `{"conversation_id", "messages": [{"text"}]}`.
- `POST /api/eval/conversations/{id}/messages`: request `{"text"}`; response `{"messages": [{"text"}]}`.

**Sources and unknowns:** pilot pack `client_brief.md`, `kickoff_transcript.md`, `README.md` and dataset metadata; [TMS sandbox documentation](https://d2fx6o52qv8n2b.cloudfront.net/). The pack is not extracted locally. Authenticated API behaviour, webhook security, reminder timing and metric conventions require verification or agreement. This is a plan, not a claim that integration works.
