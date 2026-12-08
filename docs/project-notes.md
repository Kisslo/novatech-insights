# Project notes

Planning material that used to be in the README: planned functionality, week
plan, responsibility assignment and open questions. It describes intent and
history, not the current state of the code. For what exists today, read the
[README](../README.md), [pipeline-monitoring.md](pipeline-monitoring.md) and
[n8n-workflows.md](n8n-workflows.md).

Moved unchanged on 2026-12-08, except where marked "Updated". Who does what was
written at the start of the project and is preliminary. Check it with the team
before relying on it.

## Planned Functionality

- Collect news information from selected sources.
- Identify and handle duplicates.
- Group news into topics.
- Summarize news to support editorial review.
- Produce articles for novatech-solutions.se and short LinkedIn
  posts based on Kisslo's arguments.
- Verify the sources used to develop the content.
- Support a workflow for review, approval, and publication.
- Rank topics using a model trained on Kisslo's ratings.
- Evaluate the model based on the proportion of suggestions
  Kisslo actually uses.
- Create short videos from approved articles using Videofy,
  with captions per channel for LinkedIn and Reels.
- Provide a shared overview of pipeline health so failed, skipped
  and incomplete operations can be identified and investigated.

## Delivery Plan

Each week ends with something Kisslo can review from his phone.
Dates are proposals; the order is fixed. Generation (step 4) is
not built until the selection (step 2) gives a good result.

| Week | Scope | Delivery |
|---|---|---|
| 44 | Selection: embeddings, clustering and scores | Top 20 with labels, source counts and three links |
| 45 | Telegram and search: top 5 with Skriv/Skippa, angle saved in `posts`; search and pasted text via the Python API | A selection with angle visible in Supabase |
| 46 | Writing and publishing: draft with Swedish SME angle to Telegram, publishing on approval | First article published from the phone |

Videofy, captions and the website frontend come after week 46.
From week 5 of the project, each approved article must also be
turned into a short video using Videofy; see Requirements and
Constraints for what that integration must include.

## Preliminary Responsibility Assignment

| Area | Assigned to | Scope |
|---|---|---|
| Data | Nosheen | News retrieval, duplicate handling, and results measurement. Python code for transferring articles to Videofy. |
| Topics | Mathias, Turker | News grouping and an ML model that ranks topics based on Kisslo's ratings. Evaluation of the ranking. |
| Content | Nedal | Summaries, content drafts, source verification, and the publication workflow. Customer configuration file in JSON for Videofy. |
| Video | Niclas, Hezil | Videofy integration: delivering approved articles to Videofy, the customer configuration file, and video output to Cloudflare R2. |

The areas follow the project brief. The assignment of individuals
is preliminary.

Interfaces between components and responsibility for shared
components need to be clarified. Responsibility for the publication
workflow does not automatically grant authority to approve or
publish content.

## Open Questions

- Storage and handling of generated content.
- Documentation of priority search phrases and services.
- Topic identity, regrouping and retirement of older groups.
- Processes and authority for review, approval, and publication.
- Definition of the results metrics owned by the Data area.
- Target environment for deployment and ongoing maintenance.
  The Content API runs on the same server as Videofy, with Docker
  Compose behind HTTPS.
  - Owner and payment: Novatech owns and pays for the server.
  - What runs on it: the Content API, the daily Python steps
    (collect, upload, group, rank and label) and the monitoring check.
  - Secrets (Anthropic, WordPress, Supabase): kept by Kisslo.
    If the server stops, Kisslo restarts it.
- Updated 2026-12-08: monitoring of publish, revise and keep (#99): not started. `/drafts` and
  `/revise` are meant to be recorded as stage `draft_generation`, and
  `/publish` as a new stage `publishing`, which needs migration 017. `/keep`
  was not planned to be monitored in the first design. The issue text decides.

See [the data contract](article-data-contract.md) for
remaining storage and interface decisions.
