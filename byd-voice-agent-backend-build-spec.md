# Build Spec — BYD Voice Agent Backend + Custom ElevenLabs v3 Voice Proxy

**For:** Antigravity (agentic build)
**Project:** Multilingual inbound voice agent for Steiner & Partner (BYD dealership), running on Vapi.
**This spec covers two deliverables:**
1. **Backend API** — vehicle inventory database + query endpoints + lead capture, called by Vapi tools.
2. **Custom Voice Proxy** — a server that bridges Vapi's custom-voice endpoint to ElevenLabs `eleven_v3`, so the agent can speak all four languages (German, English, Serbian, Turkish) in one premium voice.

The Vapi assistant itself already exists (Gladia Solaria STT + GPT-4o + Azure voice). This work adds the live data backend and the optional premium voice path. **Azure stays configured as the Vapi voice fallback** — do not remove it.

---

## 0. Key constraints (read first)

- **Latency ceiling: 2.5 s** end-to-end per turn. `eleven_v3` is the *expressive* model, not the *low-latency* one, so the voice proxy must stream PCM through with zero unnecessary buffering. If the proxy can't hold the budget, Azure remains the live voice and the v3 path is A/B only.
- **No "v3 conversational" model_id exists in the public API.** Use `model_id = eleven_v3`. One `eleven_v3` voice renders all four languages, including authentic Serbian — this is the whole reason to build the custom path.
- **Audio format is exact and unforgiving.** Vapi's custom voice endpoint expects **raw single-channel 16-bit PCM at the sample rate Vapi requests**. Wrong format = silence or distortion with no error.
- **Inventory is dynamic.** It must live in a queryable database, not a static file, and be updatable without redeploying.
- **Leads contain PII.** GDPR applies (German/Serbian callers). Store consent + timestamp; keep the DB access-controlled.

---

## 1. Tech stack (recommended)

- **Language/runtime:** Node.js 20+ with TypeScript. (Node's streaming model makes PCM passthrough clean, and Vapi's reference examples are Node. Python/FastAPI is an acceptable alternative if preferred.)
- **HTTP framework:** Fastify (or Express).
- **Database:** PostgreSQL (Supabase or a managed Postgres). Use Prisma or `pg` for access.
- **Hosting:** Railway, Render, or Fly.io — must provide **HTTPS with a valid SSL cert** (Vapi rejects self-signed/HTTP). Low-latency region close to the Vapi/ElevenLabs region.
- **Secrets:** environment variables only; never commit keys.

Deliver as one repo with two runnable services (or one service exposing both route groups): `api` (tools/data) and `voice` (TTS proxy).

---

## 2. Data model (PostgreSQL)

### Table: `inventory`
| column | type | notes |
|---|---|---|
| stock_id | text (PK) | unique per car |
| make | text | e.g. "BYD" |
| model | text | e.g. "ATTO 3 EVO" |
| trim | text | e.g. "Design", "Excellence AWD" |
| year | int | model year |
| body_type | text | hatchback / SUV / sedan |
| fuel_type | text | electric / hybrid (DM-i) |
| drivetrain | text | FWD / RWD / AWD |
| seats | int | e.g. 5, 7 |
| color | text | exterior color |
| price_eur | numeric | starting/listed price |
| battery_kwh | numeric | nullable |
| range_km_wltp | int | nullable |
| mileage_km | int | nullable (0 = new) |
| status | text | in_stock / reserved / sold / incoming |
| expected_delivery_date | date | nullable (for incoming stock) |
| updated_at | timestamptz | auto |

### Table: `leads`
| column | type | notes |
|---|---|---|
| lead_id | uuid (PK) | generated |
| created_at | timestamptz | auto |
| call_id | text | Vapi call id |
| caller_name | text | |
| contact_number | text | |
| language | text | de / en / sr / tr |
| vehicle_of_interest | text | model or stock_id |
| intent | text | buy / test_drive / reserve / enquiry |
| preferred_callback | text | free text |
| consent | boolean | must be true before insert |
| notes | text | short summary of the request |

---

## 3. Data ingestion

Two source spreadsheets are provided (in-stock cars; cars with expected delivery dates).

- Build a **seed/import script** (`npm run import`) that reads both spreadsheets and upserts rows into `inventory` keyed on `stock_id`. Map "expected delivery date" rows to `status = 'incoming'` with `expected_delivery_date` set.
- Build an **update path** so the dealership can refresh stock without a redeploy. Simplest: a protected `POST /admin/inventory/import` endpoint that accepts a CSV/XLSX upload and re-upserts. (A nightly sync can come later.)
- Normalize colors and model names on import (trim whitespace, consistent casing) so queries match reliably.

---

## 4. Backend API — Vapi tool endpoints

Vapi calls tools as **OpenAI-style function calls** via webhook. Each request contains one or more tool calls; respond with a `results` array. Confirm the exact envelope against Vapi's current tools docs (https://docs.vapi.ai/tools), but the shape is:

**Request from Vapi (simplified):**
```json
{
  "message": {
    "toolCalls": [
      {
        "id": "call_abc123",
        "function": { "name": "search_inventory", "arguments": { "...": "..." } }
      }
    ],
    "call": { "id": "..." }
  }
}
```

**Response your server returns:**
```json
{
  "results": [
    { "toolCallId": "call_abc123", "result": "<string the model will read>" }
  ]
}
```
`result` should be a compact, voice-friendly string or stringified JSON the model can summarize. Keep it short — this is read aloud.

### 4.1 `search_inventory`
Find cars matching caller criteria. All params optional; filter on whatever is provided.
```
arguments: {
  model?: string,            // "ATTO 3", "Seal U"
  body_type?: string,        // "SUV"
  fuel_type?: string,        // "electric" | "hybrid"
  drivetrain?: string,       // "AWD"
  min_seats?: number,        // e.g. 7 for families
  max_price_eur?: number,
  min_range_km?: number,
  color?: string,
  status?: string            // default "in_stock"
}
```
Logic: filter `inventory`, default `status='in_stock'`, sort by best fit (closeness to `max_price_eur`, then most criteria matched), return **top 3**. Each result: model, trim, price, range, drivetrain, seats, color, availability (+ `expected_delivery_date` if incoming). Return a short structured summary, not the whole table.

### 4.2 `get_vehicle_details`
```
arguments: { stock_id: string }
```
Return full detail for one car (all spec fields + status + delivery date).

### 4.3 `capture_lead`
```
arguments: {
  caller_name: string,
  contact_number: string,
  language: string,
  vehicle_of_interest?: string,
  intent: string,            // buy | test_drive | reserve | enquiry
  preferred_callback?: string,
  consent: boolean,
  notes?: string
}
```
Logic: **reject the insert if `consent` is not true.** On success, insert into `leads`, attach `call_id` from the message, return a short confirmation string. (Optional later: fire an email/SMS to the sales team — leave a hook, don't build now.)

---

## 5. Custom Voice Proxy — Vapi ↔ ElevenLabs `eleven_v3`

This is the premium single-voice path covering all four languages including Serbian.

### 5.1 Vapi side (contract)
- In the Vapi assistant, set the voice provider to **custom** and point `voice.server.url` at this proxy endpoint (e.g. `POST /tts`). See https://docs.vapi.ai/customization/custom-voices/custom-tts for the exact field names and auth.
- Vapi sends a synthesis request containing the **text** to speak and the **requested sample rate**.
- Your endpoint must respond with **raw 1-channel 16-bit PCM (pcm_s16le) at that requested sample rate** — streamed, not JSON. Stream chunks as they arrive (HTTP chunked transfer) to minimize first-audio latency.
- Authenticate the Vapi→proxy call using a shared secret / Vapi **Custom Credentials**.

### 5.2 ElevenLabs side
- Endpoint: `POST https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream`
- Headers: `xi-api-key: <ELEVENLABS_API_KEY>` (paid/premium key).
- Body:
```json
{
  "text": "<text from Vapi>",
  "model_id": "eleven_v3",
  "voice_settings": { "stability": 0.5, "similarity_boost": 0.8 }
}
```
- Query param: `output_format=pcm_24000` (or match Vapi's requested rate, e.g. `pcm_16000`). **ElevenLabs can emit PCM directly — request the exact rate Vapi asked for so NO transcoding is needed.** If the rates can't be matched, resample correctly to Vapi's requested rate.
- Pipe ElevenLabs' streamed PCM bytes straight into the Vapi HTTP response. Do not buffer the whole clip.

### 5.3 Voice selection
- Pick **one** `eleven_v3` voice from the ElevenLabs library that sounds right for a dealership and test it in all four languages (German, English, Serbian, Turkish). `eleven_v3` renders the language of the input text automatically, so one voice handles all four. Store its `voice_id` in env.

### 5.4 Latency + safety
- Target first-audio under ~1.0–1.5 s so total turn stays inside 2.5 s. Log time-to-first-byte from ElevenLabs and time-to-first-byte back to Vapi.
- **Keep Azure (`en-US-AvaMultilingualNeural` + `sr-RS-NicholasNeural`) configured as the Vapi voice fallback.** If the proxy errors or exceeds a timeout, Vapi falls back to Azure and the call continues. This is mandatory, not optional.
- Strip any stray ElevenLabs audio tags (e.g. `[laughs]`) from text before sending, unless intentionally used.

---

## 6. Vapi configuration changes (after backend is live)

1. Create the three tools (`search_inventory`, `get_vehicle_details`, `capture_lead`) pointing at the backend API URLs, with the argument schemas in §4.
2. Add a system-prompt line instructing the agent to call `search_inventory` for live stock/price (and to speak a short per-language filler before calling it), and `capture_lead` after consent.
3. (Optional premium voice) Switch voice provider to **custom** with the proxy `server.url`, keep Azure as fallback. A/B against Azure on latency before committing.

---

## 7. Security & config

- All endpoints HTTPS with valid SSL.
- Verify Vapi's request signature / shared secret on every tool and TTS call; reject unauthenticated requests.
- Secrets via env:
```
DATABASE_URL=
ELEVENLABS_API_KEY=
ELEVENLABS_VOICE_ID=
VAPI_SHARED_SECRET=
ADMIN_IMPORT_TOKEN=
PORT=
```
- Rate-limit the admin import endpoint. Log tool calls and TTS requests (without logging PII in plaintext where avoidable).

---

## 8. Acceptance criteria

**Backend**
- [ ] Both spreadsheets import cleanly into `inventory`; counts match.
- [ ] `search_inventory` returns sensible top-3 results for: "electric SUV under 45k", "7-seater", "something in white", "cheapest car".
- [ ] `get_vehicle_details` returns full spec for a valid `stock_id`.
- [ ] `capture_lead` rejects when `consent=false`; inserts a row when `consent=true`; row visible in DB with call_id.
- [ ] Responses are short and voice-friendly.

**Voice proxy**
- [ ] Returns raw 16-bit mono PCM at Vapi's requested sample rate; audio plays cleanly on a real Vapi call.
- [ ] One `eleven_v3` voice speaks German, English, Turkish, and **Serbian** intelligibly.
- [ ] First-audio latency logged; total turn stays under 2.5 s, or the result is documented so we can decide proxy vs Azure.
- [ ] Azure fallback verified: kill/timeout the proxy mid-call → Vapi falls back to Azure, call continues.

---

## 9. Deliverables

1. One repo, documented `README` with setup, env, import, and deploy steps.
2. Deployed HTTPS backend API with the three tool endpoints + admin import.
3. Deployed HTTPS voice proxy endpoint.
4. The exact Vapi tool JSON schemas (so they can be pasted into the Vapi dashboard).
5. A short note on measured v3 latency vs Azure, with a recommendation on which voice to run in production.

---

## 10. Build order (suggested)

1. DB schema + spreadsheet import. 2. `search_inventory` + `get_vehicle_details`, tested with curl. 3. `capture_lead` with consent gate. 4. Wire the three tools into Vapi, test on a live call. 5. Voice proxy (ElevenLabs PCM passthrough). 6. Wire custom voice into Vapi with Azure fallback, measure latency, A/B. 7. Harden auth, logging, admin import.
