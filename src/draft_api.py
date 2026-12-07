"""Endpoint for n8n: write an article draft for a selected post (issue #30).

    POST /drafts/{post_id}            with header X-API-Key: <TELEGRAM_API_KEY>
    POST /drafts/{post_id}?dry_run=true
    Optional JSON body: {"stance": "agree"} or {"stance": "rebut"}

The router is added to the app in telegram_api.py, which also adds the API
key check. What one call does:
1. Read the post, check its status and read its topic (draft_store.py),
   and check that a draft can be saved.
2. Write and review the draft with two Claude calls (draft_article.py).
3. Save the draft as a new version and set status draft_generated.
4. Return the texts and a list of ready Telegram messages: the article,
   the LinkedIn post and the reviewer notes in parts that fit Telegram, and
   last a message with the buttons Publicera, Ändra and Skippa.

Answers:
    200  draft saved (or dry run)
    401  wrong or missing API key
    404  no such post
    409  the post's status does not allow a draft, the topic or angle cannot
         be used, or a draft is already being written for this post
    422  invalid body, for example an unknown stance
    502  Supabase or Claude failed; a save may have an uncertain outcome
    502  "Could not start monitoring" before Claude or a write

A real call takes 30–60 seconds and costs money. dry_run=true makes no call
to Claude and saves nothing: it checks the post and returns the prompt and
an estimated cost.

Settings in .env: TELEGRAM_SOURCE (fixture or supabase, shared with
/telegram/top), CONTENT_WRITER_MODEL, CONTENT_WRITER_EFFORT and the
settings in draft_store.py.
"""

import logging
import os
import re
import threading
from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict

from api_monitoring import ApiRun
from content_tools import ClaudeError, call_claude, estimate_cost
from draft_article import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    DEFAULT_STANCE,
    MAX_OUTPUT_TOKENS,
    REVIEW_MAX_OUTPUT_TOKENS,
    REVIEW_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    UNVERIFIED_TAG,
    build_draft_prompt,
    build_review_prompt,
    check_inputs,
    write_draft,
)
from draft_store import (
    SOURCES,
    PostNotFound,
    PostNotReady,
    StoreError,
    build_row,
    check_can_generate,
    check_can_save,
    load_post,
    load_topic,
    save_version,
)
from telegram_format import (
    MAX_CALLBACK_BYTES,
    MAX_MESSAGE_CHARS,
    escape_html,
    shorten,
)

MAX_HEADLINE_CHARS = 200
# Room under Telegram's limit of 4,096 characters for the part's title line.
MAX_PART_CHARS = MAX_MESSAGE_CHARS - 200
HEADING_PATTERN = re.compile(r"#{1,6}\s+(.*)")
BOLD_PATTERN = re.compile(r"\*\*(.+?)\*\*")


# Buttons under the draft in Telegram (decided 16 Nov). n8n handles the
# presses. The prefixes differ from write/skip for topics, so n8n can tell a
# topic from a draft. The version is part of the data, so a press always
# applies to the exact version Kisslo read.
DRAFT_BUTTONS = (
    ("Publicera", "publish"),  # publish this version on the website
    ("Ändra", "revise"),  # Kisslo writes what to change, a new version is made
    ("Skippa", "keep"),  # keep the draft, do nothing more
)

logger = logging.getLogger("draft_api")
router = APIRouter()

# Posts that a draft is being written for right now. A second request for
# the same post (for example a double click in Telegram) is refused, so it
# does not pay for the same draft twice. Works because the API runs as one
# process.
_in_progress: set[int] = set()
_in_progress_lock = threading.Lock()


class DraftRequest(BaseModel):
    """Optional JSON body. Unknown fields are refused, so a typo is noticed."""

    model_config = ConfigDict(extra="forbid")

    stance: Literal["agree", "rebut"] = DEFAULT_STANCE


# -------------------- helpers


def estimate_draft_cost(
    model: str,
    prompt: str,
    article_chars: int = 6000,
    system_prompt: str = SYSTEM_PROMPT,
) -> dict:
    """Rough highest cost of both calls: ~4 characters per token, all output used.

    The review prompt does not exist before call 1, so its input is estimated
    from a typical article length. Cost is None if the model's price is unknown.
    `system_prompt` is the one for call 1 (another one for /revise, #67).
    """
    write_in = (len(system_prompt) + len(prompt)) // 4
    review_prompt = build_review_prompt("", "")
    review_in = (len(REVIEW_SYSTEM_PROMPT) + len(review_prompt) + article_chars) // 4
    write_cost = estimate_cost(model, write_in, MAX_OUTPUT_TOKENS)
    review_cost = estimate_cost(model, review_in, REVIEW_MAX_OUTPUT_TOKENS)
    total = (
        None if write_cost is None or review_cost is None else write_cost + review_cost
    )
    return {
        "input_tokens": write_in + review_in,
        "max_output_tokens": MAX_OUTPUT_TOKENS + REVIEW_MAX_OUTPUT_TOKENS,
        "max_cost_usd": None if total is None else round(total, 4),
    }


def headline_and_intro(article: str) -> tuple[str, str]:
    """The "# " headline and the first paragraph after it ("" if missing)."""
    headline, intro = "", ""
    for line in article.splitlines():
        text = line.strip()
        if text.startswith("# ") and not headline:
            headline = text[2:].strip()
        elif text and not text.startswith("#"):
            intro = text
            break
    return headline, intro


def draft_buttons(post_id: int, version: int) -> list[dict]:
    """The three buttons with callback_data "<action>:<post_id>:<version>"."""
    buttons = []
    for text, action in DRAFT_BUTTONS:
        data = f"{action}:{post_id}:{version}"
        if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
            raise ValueError(f"callback_data is longer than 64 bytes: {data}")
        buttons.append({"text": text, "callback_data": data})
    return buttons


def markdown_blocks(markdown: str) -> list[str]:
    """Markdown as Telegram HTML, one block per paragraph.

    Headings and **bold** become <b>; everything else is escaped text, so
    nothing in the draft can be read as a Telegram tag.
    """
    blocks = []
    for paragraph in re.split(r"\n\s*\n", markdown.strip()):
        lines = []
        for line in paragraph.splitlines():
            heading = HEADING_PATTERN.fullmatch(line.strip())
            if heading:
                lines.append(f"<b>{escape_html(heading.group(1))}</b>")
            else:
                lines.append(BOLD_PATTERN.sub(r"<b>\1</b>", escape_html(line.rstrip())))
        blocks.append("\n".join(lines))
    return blocks


def split_long_block(block: str, limit: int) -> list[str]:
    """Cut a block longer than `limit` at line breaks, or at spaces.

    A single line that is still too long loses its <b> tags first, so a cut
    can never leave a tag open.
    """
    pieces, current = [], ""
    for line in block.split("\n"):
        if len(line) > limit:
            line = line.replace("<b>", "").replace("</b>", "")
        words = line.split(" ") if len(line) > limit else [line]
        for i, word in enumerate(words):
            joiner = "" if not current else ("\n" if i == 0 else " ")
            if current and len(current) + len(joiner) + len(word) > limit:
                pieces.append(current)
                current, joiner = "", ""
            current += joiner + word[:limit]
    if current:
        pieces.append(current)
    return pieces


def split_into_parts(markdown: str, limit: int = MAX_PART_CHARS) -> list[str]:
    """Markdown as Telegram HTML parts of at most `limit` characters.

    Parts are cut between paragraphs, so a paragraph is only cut when it is
    longer than a whole part.
    """
    parts, current = [], ""
    for block in markdown_blocks(markdown):
        for piece in split_long_block(block, limit) if len(block) > limit else [block]:
            if current and len(current) + 2 + len(piece) > limit:
                parts.append(current)
                current = ""
            current = f"{current}\n\n{piece}" if current else piece
    if current:
        parts.append(current)
    return parts


def format_decision(draft: dict, post_id: int, version: int) -> dict:
    """The last message: the numbers and the buttons Publicera, Ändra, Skippa."""
    headline, _ = headline_and_intro(draft["article"])
    stats = draft["stats"]
    title = shorten(headline or "Utan rubrik", MAX_HEADLINE_CHARS)
    lines = [
        f"<b>Utkast v{version}: {escape_html(title)}</b>",
        "",
        f"Ord: {stats['words']}"
        f" · Avsnitt: {stats['sections']}"
        f" · {escape_html(UNVERIFIED_TAG)}: {stats['unverified']}"
        f" · Varningar: {len(draft['warnings'])}",
    ]
    if not draft["reviewed"]:
        lines.append("Obs: granskningssteget misslyckades, texten är inte granskad.")
    lines += ["", "Läs utkastet ovan och välj Publicera, Ändra eller Skippa."]
    return {
        "text": "\n".join(lines),
        "parse_mode": "HTML",
        "buttons": draft_buttons(post_id, version),
    }


def format_messages(
    draft: dict, reviewer_notes: str, post_id: int, version: int
) -> list[dict]:
    """All Telegram messages for one draft, in the order n8n sends them.

    First the article, then the LinkedIn post, then the reviewer notes, each
    split into parts that fit in one Telegram message, and last a short
    message with the buttons. Kisslo reads everything before he chooses, and
    the buttons name the exact version he read (decided with Turker 16 Nov).
    """
    sections = [
        ("Artikel", draft["article"]),
        ("LinkedIn", draft["linkedin"]),
        ("Anteckningar för granskning (publiceras inte)", reviewer_notes),
    ]
    messages = []
    for title, text in sections:
        parts = split_into_parts(text)
        for number, part in enumerate(parts, start=1):
            count = f" ({number}/{len(parts)})" if len(parts) > 1 else ""
            header = f"<b>Utkast v{version} · {title}{count}</b>"
            messages.append({"text": f"{header}\n\n{part}", "parse_mode": "HTML"})
    messages.append(format_decision(draft, post_id, version))
    return messages


def read_post(source: str, post_id: int) -> dict:
    """Read the post. Store errors become HTTP answers.

    The details stay in the server log; the caller only gets a short message.
    """
    try:
        return load_post(source, post_id)
    except PostNotFound:
        raise HTTPException(status_code=404, detail="Post not found") from None
    except StoreError as error:
        logger.error("Could not read post %s: %s", post_id, error)
        raise HTTPException(status_code=502, detail="Could not read the post") from None


# -------------------- endpoint


@router.post("/drafts/{post_id}")
def create_draft(
    post_id: int = Path(ge=1),
    dry_run: bool = Query(False),
    body: DraftRequest | None = None,
) -> dict:
    """Write, review and save a draft for the post. See the module docstring."""
    source = os.getenv("TELEGRAM_SOURCE", "fixture").strip()
    if source not in SOURCES:
        logger.error("TELEGRAM_SOURCE must be fixture or supabase, not %r", source)
        raise HTTPException(status_code=500, detail="Server is not configured")
    stance = body.stance if body is not None else DEFAULT_STANCE
    model = os.getenv("CONTENT_WRITER_MODEL", DEFAULT_MODEL)
    effort = os.getenv("CONTENT_WRITER_EFFORT", DEFAULT_EFFORT)

    post = read_post(source, post_id)
    run_kind = "dry_run" if dry_run else "real"
    details = {
        "action": "generate",
        "run_kind": run_kind,
        "post_id": post_id,
        "topic_id": post["topic_id"],
        "stance": stance,
        "model": model,
        "phase_reached": "read_post",
        "reviewed": False,
        "review_guard_kept_original": None,
        "warnings_count": 0,
        "draft_id": None,
        "version": None,
        "save_outcome": "not_attempted",
        "monitoring_error": None,
    }
    api_run = ApiRun.start(
        "draft_generation",
        "read_only" if dry_run else "write",
        post_id,
        post["topic_id"],
        details,
        ("draft_generation",),
    )
    metrics = {
        "tokens_in": None,
        "tokens_out": None,
        "usage_cost_usd": None,
        "estimated_cost_usd": None,
        "draft_words": None,
        "unverified_tags": None,
    }
    run_finished = False
    finish_error = None
    in_progress_added = False

    def finish_run(status):
        nonlocal run_finished, finish_error
        if api_run is not None and not run_finished:
            run_finished = True
            finish_error = api_run.finish(status, metrics, details)

    try:
        try:
            check_can_generate(post)
        except PostNotReady as error:
            details["reason_code"] = "post_status"
            raise HTTPException(status_code=409, detail=str(error)) from None

        details["phase_reached"] = "read_topic"
        try:
            topic = load_topic(source, post["topic_id"])
        except PostNotFound:
            raise HTTPException(status_code=404, detail="Post not found") from None
        except PostNotReady as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except StoreError as error:
            logger.error("Could not read post %s: %s", post_id, error)
            raise HTTPException(
                status_code=502, detail="Could not read the post"
            ) from None

        angle = post.get("kisslo_angle") or ""
        details["phase_reached"] = "check_inputs"
        try:
            check_inputs(topic, angle, stance)
        except ValueError as error:
            details["reason_code"] = "inputs_unusable"
            raise HTTPException(status_code=409, detail=str(error)) from None

        if dry_run:
            prompt = build_draft_prompt(topic, angle, stance)
            estimate = estimate_draft_cost(model, prompt)
            metrics["estimated_cost_usd"] = estimate["max_cost_usd"]
            details.update(phase_reached="respond", outcome="completed")
            finish_run("success")
            response = {
                "dry_run": True,
                "source": source,
                "post_id": post_id,
                "topic_id": topic["id"],
                "stance": stance,
                "model": model,
                "estimate": estimate,
                "prompt": prompt,
            }
            if api_run is not None:
                response.update(
                    run_id=api_run.run_id,
                    correlation_id=api_run.correlation_id,
                    monitoring_error=finish_error,
                )
            return response

        with _in_progress_lock:
            if post_id in _in_progress:
                details["reason_code"] = "duplicate_request"
                raise HTTPException(
                    status_code=409,
                    detail=f"A draft is already being written for post {post_id}.",
                )
            _in_progress.add(post_id)
            in_progress_added = True
        details["phase_reached"] = "check_save"
        # Asked before Claude is called, so that a missing drafts table
        # is found before any money is spent.
        try:
            check_can_save(source)
        except StoreError as error:
            logger.error("Drafts cannot be saved: %s", error)
            raise HTTPException(
                status_code=502, detail="Drafts cannot be saved"
            ) from None

        details["phase_reached"] = "generate"
        try:
            draft = write_draft(topic, angle, stance, model, effort, call=call_claude)
        except (ClaudeError, ValueError) as error:
            logger.error("Could not write a draft for post %s: %s", post_id, error)
            raise HTTPException(
                status_code=502, detail="Could not write the draft"
            ) from None

        details.update(
            reviewed=draft["reviewed"],
            review_guard_kept_original=draft.get("review_guard_kept_original"),
            warnings_count=len(draft["warnings"]),
        )
        metrics.update(
            tokens_in=draft["tokens_in"],
            tokens_out=draft["tokens_out"],
            usage_cost_usd=draft["cost"],
            draft_words=draft["stats"]["words"],
            unverified_tags=draft["stats"]["unverified"],
        )
        details["phase_reached"] = "save"
        row = build_row(post, draft, stance, model)
        try:
            saved = save_version(source, post, row)
        except PostNotFound:
            details.update(
                outcome="request_rejected",
                reason_code="status_changed_during_generation",
                save_outcome="failed",
            )
            raise HTTPException(status_code=404, detail="Post not found") from None
        except PostNotReady as error:
            # The status changed while the draft was being written.
            details.update(
                outcome="request_rejected",
                reason_code="status_changed_during_generation",
                save_outcome="failed",
            )
            raise HTTPException(status_code=409, detail=str(error)) from None
        except StoreError as error:
            details.update(
                outcome="infrastructure_failure",
                save_outcome="uncertain" if error.uncertain else "failed",
            )
            logger.error("Could not save the draft for post %s: %s", post_id, error)
            raise HTTPException(
                status_code=502, detail="Could not save the draft"
            ) from None
        details.update(
            draft_id=saved["draft_id"],
            version=saved["version"],
            save_outcome="confirmed",
            phase_reached="respond",
            outcome="completed",
        )
        finish_run("success")
    except HTTPException as error:
        details["http_status"] = error.status_code
        if "outcome" not in details:
            if error.status_code == 409:
                details["outcome"] = "request_rejected"
                details.setdefault("reason_code", "post_status")
            else:
                details["outcome"] = "infrastructure_failure"
        raise
    except Exception:
        details.update(outcome="infrastructure_failure", http_status=500)
        logger.exception("Draft generation failed for post %s", post_id)
        raise
    finally:
        if in_progress_added:
            with _in_progress_lock:
                _in_progress.discard(post_id)
        if api_run is not None and not run_finished:
            if "outcome" not in details:
                details["outcome"] = "infrastructure_failure"
            finish_run("failed")

    response = {
        "dry_run": False,
        "source": source,
        "post_id": post_id,
        "topic_id": topic["id"],
        "draft_id": saved["draft_id"],
        "version": saved["version"],
        "status": saved["status"],
        "stance": stance,
        "reviewed": draft["reviewed"],
        "stats": draft["stats"],
        "warnings": draft["warnings"],
        "cost_usd": None if draft["cost"] is None else round(draft["cost"], 4),
        "messages": format_messages(
            draft, row["reviewer_notes"], post_id, saved["version"]
        ),
        "article": draft["article"],
        "linkedin": draft["linkedin"],
        "reviewer_notes": row["reviewer_notes"],
        "source_news_ids": draft["source_news_ids"],
    }
    if api_run is not None:
        response.update(
            run_id=api_run.run_id,
            correlation_id=api_run.correlation_id,
            monitoring_error=finish_error,
        )
    return response
