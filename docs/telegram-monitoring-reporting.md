# Telegram handover reporting

Status: Python endpoint and contract for issue #76. n8n HTTP nodes are not
changed by this work.

n8n sends a final report for each bounded automated handover to Python.
Python records it in `public.pipeline_runs` with stage `telegram`; n8n does not
write monitoring rows. Do not keep a report run open while waiting for Kisslo.
Report a later callback or reply as its own operation.

## Request

```http
POST /monitoring/telegram
X-API-Key: <TELEGRAM_API_KEY>
Content-Type: application/json
```

Use the same API key as the other Python endpoints. This route needs
`SUPABASE_URL` and `SUPABASE_KEY` configured in the Python service.

| Field | Required | Meaning |
|---|---|---|
| `operation` | yes | One of `topic_list`, `topic_selection`, `angle_prompt`, `angle_saved`, `draft_handoff`, `draft_messages` |
| `status` | yes | Final shared status: `success`, `partial`, `failed` or `no_data` |
| `mode` | yes | `read_only` only if no send or database write was attempted; otherwise `write` |
| `idempotency_key` | no | Opaque string, maximum 200 characters; hashed before storage |
| `execution_id` | no | n8n numeric execution ID encoded as a string, maximum 200 digits |
| `correlation_id` | no | Related-run UUID; Python finds one by `topic_id` or creates one if omitted |
| `topic_id`, `post_id`, `draft_id`, `version` | no | Existing record/version identifiers; positive integers |
| `operation_started_at`, `operation_finished_at` | no | Paired timezone-aware ISO-8601 timestamps for this bounded operation |
| `api_outcome` | no | `success`, `failed`, `uncertain`, `not_attempted` or `not_applicable` |
| `api_http_status` | no | HTTP status from the API called by the workflow, 100–599 |
| `expected_messages`, `confirmed_messages`, `failed_messages`, `uncertain_messages` | no | Nonnegative counts; use `null` when unknown |
| `database_updates` | no | Nullable list of per-update operation/outcome pairs |
| `message_results` | no | Nullable list of per-message result/index and optional Telegram message ID |

Example (fake identifiers and results):

```json
{
  "operation": "draft_messages",
  "status": "partial",
  "mode": "write",
  "idempotency_key": "7842:draft_messages",
  "execution_id": "7842",
  "topic_id": 321,
  "post_id": 654,
  "draft_id": 987,
  "version": 2,
  "operation_started_at": "2026-12-07T10:00:00Z",
  "operation_finished_at": "2026-12-07T10:00:08Z",
  "api_outcome": "success",
  "api_http_status": 200,
  "expected_messages": 3,
  "confirmed_messages": 2,
  "failed_messages": 1,
  "uncertain_messages": null,
  "database_updates": [
    {"operation": "angle_saved", "outcome": "confirmed"}
  ],
  "message_results": [
    {"index": 1, "outcome": "accepted", "telegram_message_id": 4101},
    {"index": 2, "outcome": "accepted", "telegram_message_id": 4102},
    {"index": 3, "outcome": "failed"}
  ]
}
```

Allowed `operation` values: `topic_list`, `topic_selection`, `angle_prompt`,
`angle_saved`, `draft_handoff`, `draft_messages`.

The request is an allowlist: extra fields are rejected. It accepts record IDs,
counts, outcomes and Telegram message IDs, but never message content,
credentials, prompts or Kisslo's angle. `database_updates` operations are `post_created`, `post_reset_for_angle`,
`angle_saved`, `topic_marked_skipped`, `topic_marked_selected`,
`topic_marked_shown` and `prompt_message_id_saved`; each outcome is `confirmed`,
`failed`, `uncertain` or `not_attempted`. Message results use `accepted`,
`failed`, `uncertain` or `not_attempted`. “Accepted” means the Telegram API
accepted the send; it does not mean Kisslo read it.
The `database_updates` and `message_results` arrays may be `null` when
item-level outcomes are unavailable; an empty array means no item-level
operations/results occurred.

`idempotency_key` is optional, opaque text up to 200 characters. Python can
accept either `callback_query.id` or the n8n execution ID converted to a string;
the endpoint does not validate their origin or semantics. A composite string
such as `<execution_id>:<operation>` is also accepted. Use a distinct key for
each report within an execution. Python stores only a hash of the key and
derives the run ID deterministically from it. Repeating the same key and same
report returns the existing run; reusing it for different report data returns
409. Without a key, Python creates a new run ID and duplicate reports cannot
be deduplicated.

`execution_id` is an optional numeric string reference, limited to 200 digits.
`correlation_id` is an optional UUID; if omitted, Python reuses the latest
correlation for the topic when available, otherwise it creates one.
`operation_started_at` and `operation_finished_at` are optional ISO-8601
timestamps with time zones and must be provided together. They describe only
the bounded automated operation, not time waiting for Kisslo.

Unknown counts must be `null`, not zero. Zero is valid only when known. Omit
or set to `null` any count that n8n cannot determine. The message outcome list
contains indices and results only, never message text.

## Status and mode

The endpoint rejects (422) a report that contradicts itself: `success` with a
failed or uncertain API outcome, database update or message, or `read_only`
with sends or database writes. Use `partial` or `failed` instead.

The final `status` must be one of the shared terminal statuses:

| Status | Use |
|---|---|
| `success` | All required work is confirmed, including relevant database updates and sends |
| `partial` | Some useful work is confirmed, while another operation failed or is uncertain |
| `failed` | The operation failed and no useful result was confirmed |
| `no_data` | There was nothing to process and no technical error |

Do not use `failed` for waiting on Kisslo. Use `mode: read_only` only when the
reported operation attempted no send or database write; otherwise use
`write`. Report confirmed Telegram sends and database updates separately.
Timeouts are `uncertain`, not proof that an operation did not happen. Duplicate
or stale callbacks should be represented as expected outcomes in the report,
not silently labeled infrastructure failures. Reporting never triggers a
business resend or status transition.

## Response and errors

Confirmed report:

```json
{
  "run_id": "23f4bb66-c2bc-5f80-8c28-16b063e804af",
  "correlation_id": "c07ad6f7-87a8-43dc-8ccf-30e2fa79da9b",
  "status": "partial",
  "recorded": true,
  "duplicate": false
}
```

A repeated idempotent report returns the same IDs and status with
`"duplicate": true`. Do not treat a failed report response as confirmation.

| HTTP | Meaning |
|---|---|
| 200 | Report was confirmed recorded, or the matching idempotent report already exists |
| 401 | Missing or invalid API key |
| 409 | Idempotency key already belongs to different report data |
| 422 | Invalid field, value, timestamp or unsupported extra field |
| 502 | Python could not confirm recording in Supabase; the result may be uncertain |
| 503 | API key or Supabase monitoring configuration is missing |

After an ambiguous reporting timeout, the caller may submit the same report
again with the same key. This only retries recording the report; it must not
repeat Telegram sends, draft generation or database business operations. If no
key was supplied, a repeated report creates another run.

## Current coverage

The exported workflows document does not include the workflow that reads
`GET /telegram/top` and sends the topic list. The request contract supports
reporting it, but its actual caller and operations remain unknown. The
`Callback` workflow can report selection, angle, draft handoff and draft
message outcomes when Turker adds reporting nodes later. Publish, revise and
keep reporting are outside this endpoint's issue #76 scope.
