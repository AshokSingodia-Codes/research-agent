# Security Architecture & Threat Model

## 1. Authentication & Key Handling
- **Per-User Hashed Keys**: Raw API keys are never stored in the database or Redis. Keys are hashed with `SHA-256(f"{API_KEY_PEPPER}:{raw_key}")` and verified using `hmac.compare_digest`.
- **Caller Identity**: Authenticated requests resolve to `user_id` (never the raw key). Rate-limit and quota Redis keys are keyed by `user_id`.
- **Frontend**: `static/js/app.js` holds the API key strictly in memory for the active page session (never persisted to `localStorage`), and uses short-lived (60s), single-use, `run_id` + `owner_id`-scoped HMAC stream tokens for `EventSource`.
- **Run Ownership**: Every `/v1/research/{id}*` route verifies `owner_id == caller_id` (unless `ADMIN_API_KEY` is used) and returns `404` for non-owned runs to prevent run ID enumeration.

## 2. SSRF & Outbound Fetch Hardening
- **Pre-flight & Per-Hop Validation**: `is_safe_url()` blocks non-`http`/`https` schemes and private, loopback, link-local, multicast, reserved, and cloud-metadata (`169.254.169.254`) IPs.
- **Connect-Time Peer-IP Check**: `SSRFSafeTransport` / `SSRFSafeBackend` inspects the connected socket's peer IP (`server_addr`) before sending HTTP requests to defeat DNS rebinding.
- **Redirects & Caps**: Redirects are handled manually (`follow_redirects=False`, max 3 hops) with `is_safe_url()` re-validated on every hop. Content-Type is restricted to HTML, plain text, and PDF, with a 2 MB response size cap (`MAX_RESPONSE_BYTES`).

## 3. Prompt-Injection Defense
- **Sanitization**: `app/services/sanitizer.py` strips control characters and neutralizes instruction-override patterns (`ignore previous instructions`, `system prompt:`, `<|im_start|>`, etc.) in extracted web/PDF text.
- **Data Delimiters**: All external source text and excerpts are wrapped in `<untrusted_source_content>` blocks, and system prompts (`researcher.md`, `writer.md`, `critic_*.md`) explicitly instruct models to treat those blocks strictly as untrusted data.
- **Structured Output Validation**: Every LLM response is validated against strict Pydantic schemas with bounded repair attempts (`MAX_REPAIR_ATTEMPTS`).

## 4. Fail-Closed Production Controls
When `ENV=production`, startup fails immediately if:
- `USE_FAKE_REDIS` is `true`
- `REDIS_URL` is missing or targets `localhost`/`127.0.0.1`
- `STREAM_TOKEN_SECRET` or `CHECKPOINT_HMAC_KEY` is `< 32` characters
- `API_KEY_PEPPER` is `< 16` characters
- `CORS_ORIGINS` contains `*`
Rate limiters and quota checks fail closed with HTTP `503` if Redis is unavailable.

## 5. Known Limitations
- **Runtime Citation Claim-Support Filter**: The runtime claim-support check in `app/services/citation_validator.py` uses lexical NLI token overlap as a fast, deterministic first-pass filter; replacing or augmenting it with a full NLI model or LLM-based verifier at runtime is a future improvement.

