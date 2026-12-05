# 10. Waswa AI privacy audit (K2) — 1 December 2026

Status: **findings and proposals for review. Nothing has been changed** — no
provider setting, no stored conversation, no deployment.

How this was established: code search of `navas-core-apis`, the CMS, OLIWA web
and OLIWA mobile; read-only queries of the shared database; a scan of 363
recorded model requests (`tests/waswa_eval/reports/2026-11-30-waswa-optimisation/runs/*-payloads.json`);
OpenRouter's and OpenAI's published documentation (links below, read 1 Dec
2026), cross-checked against OpenRouter's public endpoint lists. Items marked
**[unverified]** could not be confirmed from here.

## 1. Findings

| # | Finding | Severity |
|---|---|---|
| P1 | **Requests may be served by a provider that retains them.** Waswa sends no routing preference, so `openai/gpt-4o` goes to either Azure or OpenAI. OpenRouter's zero-data-retention (ZDR) list includes Azure's gpt-4o and **not** OpenAI's. OpenAI keeps API data for abuse monitoring "for up to 30 days" (its own API terms); whether that applies to OpenRouter's account is **[unverified]**. | High |
| P2 | **OpenRouter account settings are unknown.** OpenRouter stores prompts only if *Observability logging* or the *product-improvement* opt-in is on (both off by default) and always keeps metadata (token counts, latency). The account's actual settings can only be seen in its dashboard. **[unverified]** | High |
| P3 | **No retention limit on any Waswa table.** 14 `dll_waswa_*` tables, nothing ever deleted; oldest records 18 Sep 2026. Conversations and messages hold customers' questions and Waswa's answers (vehicle names, plates, figures, payments). | High |
| P4 | **Closed accounts keep their Waswa data indefinitely.** Deactivating a user or deleting a client is a soft delete; no Waswa row is touched. There is no deletion-request (erasure) procedure. | High |
| P5 | **Every model call carries the user's full name and payment history** — the five latest payments with amounts and statuses, and totals by status — whatever was asked (363 of 363 recorded calls). | Medium |
| P6 | **A real client id is in the active prompt (v10)** — the "Another account" example uses a real customer's id, so it goes to the provider with every call. | Medium |
| P7 | **Vehicle coordinates reach the provider occasionally** (7 of 363 calls, from live-position results). | Low–Medium |
| P8 | **No contractual cover confirmed.** OpenRouter publishes a DPA (OpenRouter is processor, we are controller; customer must restrict "Sensitive Data"); a signed DPA may require the enterprise tier **[unverified]**. Underlying providers' terms come through OpenRouter's "AI Model Terms". | Medium |
| P9 | **Backup retention unknown** — no backup configuration in the repository. **[unverified]** | Medium |

What is **fine**:
- **One AI path only.** `endpoints/assistant.py` is the only code that calls an AI provider (OpenRouter). The CMS, OLIWA web and OLIWA mobile all go through `/assistant/chat`; no app holds a key or calls a provider directly. No embeddings or other AI services are used.
- **No model training on this data by default**: OpenAI's API does not train on API data unless opted in; OpenRouter does not train on prompts unless the product-improvement opt-in is on.
- **Not sent to the provider**: emails, phone numbers, VINs, passwords, payment card or mobile-money numbers (none found in 363 calls).
- **No end-user identifier** is sent to OpenRouter (no `user` field).
- **Server logs** do not record questions or answers (only OpenRouter error text and counts).
- **Google Places** (route probe only) receives coordinates and a place type, no identity.
- Customer isolation, permissions and the hash-chained audit log are unaffected by anything proposed here.

## 2. Data flow — what reaches each external service

```
OLIWA mobile ─┐
OLIWA web    ─┼─► /assistant/chat (navas-core-apis) ─► OpenRouter ─► Azure  or  OpenAI   (today: either)
CMS          ─┘          │
                         ├─► Google Places (route probe only): lat/lng + place type
                         └─► shared Postgres: conversations, messages, evidence, feedback,
                             transparency log  (kept indefinitely)
```

Sent to OpenRouter on **every** call:
| Part | Contents | Personal / sensitive |
|---|---|---|
| Stored prompt (v10) | Instructions, examples | One real client id (P6) |
| Standing instructions, tool definitions | Rules, tool schemas | None |
| Account context | Role, account type, client (tenant) name, products, subscribed units, token packs, unread alerts, **user's full name, payment history with amounts** | Name, financial (P5) |
| History | Last 10 messages of the conversation (older answers cut to 1,200 characters) | Whatever was discussed |
| Question | The user's text | Whatever they type |

Sent **when a tool is used**:
| Tool results | Contents |
|---|---|
| Fleet | Vehicle names/plates, IMEIs, status, last-report times, trips (dates, distances, speeds), alerts (vehicle, geofence, time), geofence names/descriptions, occasionally coordinates (P7) |
| Documents / app guide / products | Approved document text, catalogue entries |
| Staff only | Client ids and names (client_find), company-wide counts |

Not sent: driver phone numbers or emails, VINs, credentials, payment instruments.

## 3. Recommended provider configuration

| Setting | Where | Recommendation | Verified? |
|---|---|---|---|
| Zero data retention | Per request | `"provider": {"zdr": true, "data_collection": "deny"}` — routes gpt-4o to Azure (ZDR) only | Fields and Azure-only result verified (docs + public endpoint list) |
| ZDR / provider training | OpenRouter account → Settings → Privacy | Enable **ZDR only** (excludes "Safety Retention" endpoints); keep provider training **off** | Settings documented; account state **unknown — owner to check** |
| Prompt logging | Account → Observability | **Off** | Documented default off; account state unknown |
| Product-improvement opt-in | Account → Privacy | **Off** | Documented default off; account state unknown |
| DPA | OpenRouter | Accept/sign the DPA; confirm whether enterprise tier is required | DPA text verified; tier requirement unverified |

Consequence to accept: with ZDR required there is **one** provider for gpt-4o (Azure). If Azure is unavailable the request fails rather than falling back to a retaining provider. Waswa already retries busy/unavailable responses and tells the user to try again. To be measured before rollout.

Sources: openrouter.ai/docs/guides/privacy/data-collection · /docs/guides/privacy/logging ·
/docs/features/provider-routing · /docs/guides/features/zdr · /api/v1/endpoints/zdr ·
/api/v1/models/openai/gpt-4o/endpoints · openrouter.ai/data-processing-agreement ·
developers.openai.com/api/docs/guides/your-data · openai.com/enterprise-privacy

## 4. Proposed retention policy (periods to be confirmed — legal review advised under the Uganda Data Protection and Privacy Act 2019 and Kenya's Data Protection Act 2019)

| Data | Proposed period | Notes |
|---|---|---|
| Conversations, messages, evidence, per-message transparency entries | **180 days after the conversation's last activity** | Configurable (`WASWA_RETENTION_DAYS`) |
| — conversation with **unresolved feedback** | Until resolved, then 180 days | Reviewers need it |
| — message a **correction was written from** (`dll_waswa_answers.source_message_uid`) | Message text removed at 180 days; the correction keeps its own text | The correction is curated content, not a customer record |
| Feedback (verdict and note) | 1 year after resolution | Quality history |
| Token usage per answer | Kept as **daily totals per account** (no text) before messages are removed | Limits and cost reporting need counts, not content |
| Closed account (user deactivated / client deleted) | All its Waswa conversations removed **30 days** after closure | Grace period for reactivation |
| Deletion request | Removed **within 7 days**, on request, by account | Recorded in the audit log (counts only) |
| Audit log (`dll_audit_events`) | Unchanged by this policy | Hash-chained; its own retention needs a separate decision |
| Backups | Must expire within **35 days** so removed data leaves backups within that window | Backup configuration to be confirmed |
| Approved documents, corrections, prompts | Not personal data; kept while in use | Unchanged |

## 5. Implementation plan

**A. Provider privacy (code, behind a setting)**
1. `assistant._call_model` adds `provider: {"zdr": true, "data_collection": "deny"}` when `WASWA_PROVIDER_ZDR` is on (default on). Log which provider served each answer (OpenRouter returns it) and store it with the answer's usage.
2. Owner checks and sets the OpenRouter account settings in section 3; accepts the DPA.
3. Measure: 34-question acceptance run with ZDR on — accuracy, model time, failures.

**B. Minimisation (code + prompt)**
4. Account context: send **role, not full name**; replace the payment history with one line ("payments on record: N, latest DATE") and add an `account_payments` tool that returns the detail only when a payment or billing question needs it.
5. Prompt **v11**: v10 with the example client id replaced by an invented one. Load inactive, test, activate on approval (same procedure as v10).
6. Round coordinates in tool results sent to the model to 3 decimal places (~100 m), keeping exact values server-side.

**C. Retention (code + migration)**
7. Migration 065: `dll_waswa_usage_daily` (account, day, prompt/completion tokens, answers).
8. `waswa_retention.py`: nightly job (existing scheduler) that, for conversations past retention and not protected, rolls usage into daily totals, then deletes children first (evidence → offers → transparency → feedback → messages → conversations) in batches, in one transaction per batch, and writes one audit event with counts only. `--dry-run` prints what it would remove.
9. Closed accounts: the same job removes conversations of accounts deactivated/deleted more than 30 days ago.
10. Deletion requests: `scripts/waswa_delete_account_data.py <account_uid>` (staff), dry-run first, audit event with counts.
11. Document the policy in `docs/waswa-ai/06-security-and-privacy.md`.

**Tests**
- Request carries the `provider` block when enabled, not when disabled; served provider recorded.
- Context contains no full name and no payment amounts; `account_payments` returns the detail for the account's own client only (customer isolation tests reused).
- v11 contains no real client id (test scans the prompt for ids present in `dll_client_accounts`).
- Retention: selects only conversations past retention; never one with unresolved feedback; keeps corrections; deletes children before parents; leaves no orphans; rolls usage into daily totals first; dry-run changes nothing; closed-account and deletion-request paths only touch that account.
- Existing Waswa, fleet and alert suites; acceptance run (accuracy, tokens, time) with ZDR and minimisation on.

**Decisions needed before implementation**
1. Retention periods in section 4 (and legal review).
2. Accept ZDR-only routing (Azure-only for gpt-4o) and its single-provider risk.
3. OpenRouter account settings and DPA — owner action; I cannot see the dashboard.
4. Backup retention — who manages database backups?
