# n8n workflows

This document describes the n8n workflows as they appear in two exported JSON files (`Callback` and `My workflow`, exported 2026-12-07). Everything outside "Open questions" is read from the workflow configuration in the exports. Anything the exports cannot prove is listed under "Open questions".

The exports have been scrubbed of API keys, chat IDs, internal URLs and project URLs. The n8n credentials (`Telegram account`, `Supabase account`) appear only as references and contain no secrets in the files.

## Overview

| Workflow | Trigger | Status at export | Purpose (read from the nodes) |
|---|---|---|---|
| My workflow | Schedule Trigger, every hour (a manual trigger exists but is disabled) | `active: false` (inactive) | Reads RSS sources and stores news items in the `news` table |
| Callback | Telegram Trigger (`callback_query` and `message`) | `active: true` | Handles button presses and replies in Telegram and calls the Python API for drafts |

Neither file calls the other. There is no Execute Workflow node in either of them. The only link between them is the database (Supabase).

## My workflow

Node order:

1. **Schedule Trigger**: hourly interval.
2. **Get many rows** (Supabase): fetches all rows in `rss_feeds` where `active = true`.
3. **RSS Read**: reads each feed URL. `retryOnFail` with `maxTries: 2` and `onError: continueRegularOutput`, so one failing feed does not stop the rest.
4. **Edit Fields**: adds a `source` field with the feed name.
5. **Code in JavaScript**:
   - skips rows without a title or link,
   - removes duplicates by `link` within the same run,
   - assigns a subject by keyword, in this order: AI, Startups, Business, Tech, otherwise Other,
   - sets `published` from `isoDate` or `pubDate` (current time if missing),
   - sets `description` from the source's `contentSnippet` or `content`.
6. **Aggregate**: collects all items into one list.
7. **HTTP Request**: `POST` to the Supabase REST table `news` with `on_conflict=link` and the header `Prefer: resolution=ignore-duplicates`. Links that are already stored are skipped. Authentication uses the `Supabase account` credential.

The subjects in step 5 are assigned by simple keyword rules. They are not the same as the ML topic grouping.

## Callback

The Telegram Trigger listens for `callback_query` and `message`. A Switch node picks a branch from the first part of `callback_data` (before `:`), or from whether the update is a text message. `callback_data` has the form `<action>:<id>[:<version>]`.

| Branch | What happens |
|---|---|
| `write` | Looks up `posts` by `topic_id`. If a row exists it is updated (`status = awaiting_angle`, `telegram_chat_id`, `kisslo_angle = null`), otherwise a row is created. Sends a message asking for an angle (forceReply) and stores the prompt message ID in `telegram_prompt_message_id`. |
| `skip` | Sets `status = skipped` on the topic in the `topics` table. |
| Message (text) | Finds the row in `posts` by chat, `telegram_prompt_message_id` (a reply to the prompt) and `status = awaiting_angle`. Stores the text in `kisslo_angle`, sets `status = angle_received` and calls `POST /drafts/{id}` with `stance: agree` (120 s timeout). Forwards the API's messages to Telegram, with the buttons Publicera, Ändra and Skippa when the API returns buttons. |
| `publish` | Answers the callback, edits the message text and calls `POST /drafts/{id}/publish` with the version. On a 2xx response the API's messages are forwarded, otherwise the error `detail` or a fallback text is sent. |
| `revise` | Sends "Vad vill du ändra?" and stores the prompt ID in `telegram_revise_prompt_message_id`. The next text reply fetches the latest version from `post_drafts` and calls `POST /drafts/{id}/revise?dry_run=false` with `version` and `change_request`. Messages containing "Anteckningar för granskning" are filtered out before the draft is sent with buttons. |
| `keep` | Calls `POST /drafts/{id}/keep` with the version. The node has no downstream connection, so no confirmation is sent to the user. |

All calls to the Python API send an `X-API-Key` header. In the exports the key value is written directly in the node headers (not as a saved credential), which is why the values are replaced with `REDACTED` here.

## Tables written by the workflows

| Table | Written by | Fields and values |
|---|---|---|
| `news` | My workflow | news items, unique on `link` |
| `posts` | Callback | `status` (`awaiting_angle`, `angle_received`), `telegram_chat_id`, `kisslo_angle`, `telegram_prompt_message_id`, `telegram_revise_prompt_message_id` |
| `topics` | Callback | `status = skipped` |

The Python API writes the other statuses and `pipeline_runs`. Nothing in the exports logs n8n executions or Telegram sends to `pipeline_runs`.

## Relevance for monitoring (#76)

- Telegram messages are sent by n8n nodes. The status fields in `posts` and `topics` show that steps were passed, but they do not prove exactly which messages were sent.
- Handover 4 (draft messages) therefore cannot be assessed from the tables alone.

## Known risks in the n8n workflows

Observed in the exports. They are not changed by #76, which must not change
callback behavior. They need a decision by the workflow owner (Turker).

- **`write` does not set `topics.status = selected`.** The branch updates or
  creates the `posts` row only, although `docs/telegram-selection-storage.md`
  describes the topic as marked selected. Whether another workflow does it is
  unknown.
- **A repeated `write` can overwrite the angle.** For an existing `posts` row
  the update sets `kisslo_angle = null` and `status = awaiting_angle` without
  checking the current status. A duplicate or stale `write` callback after the
  angle was saved can clear it. Whether this happens in operation is not known.
- **Telegram sends are not logged.** Nothing in the exports writes sends to
  `pipeline_runs`. `POST /monitoring/telegram` exists for this, but no n8n node
  calls it yet (see `telegram-monitoring-reporting.md`).
- **The `keep` branch has no downstream node**, so the user gets no
  confirmation. It is not known whether that is intended.
- **API keys are written directly in the HTTP node headers** (five nodes)
  instead of a saved credential. Exports must be scrubbed before they are
  shared, and rotating the key means editing each node.

## Open questions

To be answered before this document is considered complete:

1. Is My workflow intentionally inactive, and if so, what loads new items into `news`?
2. What sends the first Telegram message with the topic suggestions and buttons (`write:<id>`, `skip:<id>`)? It is not in either export.
3. Should `description` (the source text snippet) be stored in `news`, given the requirement that source text is never copied in?
4. Is it intentional that `keep` gives the user no reply?
5. Where does the Python API that the workflows call run? The exports only show that it is reached through a public tunnel URL.

## Limitations

This document says nothing about why the workflows are built this way, whether they have run successfully, or how often. That cannot be read from the exports.