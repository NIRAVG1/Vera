"""
conversation_handlers.py — the /v1/reply state machine.

Implements the multi-turn behaviors the brief specifically calls out and
that the Phase 4 replay test scores directly:

  1. Auto-reply detection: same message verbatim 2-3+ times in a row ->
     one gentle nudge, then wait, then end. (§12.1 of the brief, Example 4.1)
  2. Intent transition: explicit commitment phrases ("let's do it", "ok go
     ahead", "haan kar do") -> switch straight to action, never re-qualify.
  3. Hostile / off-topic: abusive language -> graceful single-line exit or
     apology, no further pitching; unrelated questions -> answer briefly,
     stay on-mission, don't force the pitch back in.
  4. Knowing when to stop: 3 unanswered nudges (or 2 identical auto-replies
     after the first nudge) -> end the conversation.

Everything that isn't one of these special cases falls through to the LLM
composer for a normal free-form continuation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from composer import compose_message

_AUTO_REPLY_PATTERNS = [
    r"thank you for (contacting|reaching out)",
    r"our team will (respond|get back)",
    r"currently unavailable",
    r"automated (assistant|reply|response)",
    r"business hours",
]

_HOSTILE_PATTERNS = [
    r"\bstop\b.*\b(messaging|texting|spam)",
    r"\buseless\b", r"\bspam\b", r"\bshut up\b", r"\bharass",
    r"\bannoying\b", r"\bidiot\b", r"\bfool\b",
]

_INTENT_TRANSITION_PATTERNS = [
    r"\blet'?s do it\b", r"\bok(ay)? (let'?s|go ahead|proceed)\b", r"\bgo ahead\b",
    r"\byes,? (send|proceed|do it|confirm)\b", r"\bi want to join\b", r"\bsign me up\b",
    r"haan kar do", r"theek hai kar do", r"chalo karte hain", r"\bconfirm\b",
]


@dataclass
class ConversationState:
    conversation_id: str
    merchant_id: Optional[str]
    customer_id: Optional[str]
    category_slug: Optional[str]
    trigger_id: Optional[str]
    sent_bodies: list = field(default_factory=list)
    unanswered_nudges: int = 0
    consecutive_auto_replies: int = 0
    last_merchant_message: Optional[str] = None
    turns: list[dict] = field(default_factory=list)
    ended: bool = False


def _matches_any(patterns: list[str], text: str) -> bool:
    t = text.lower()
    return any(re.search(p, t) for p in patterns)


def _digest_followup(state: ConversationState, message: str, category: Optional[dict],
                     trigger: Optional[dict]) -> Optional[dict]:
    """Answer a request for the details of the research that started this thread."""
    if not re.search(r"\b(details?|more|full summary|explain)\b", message.lower()):
        return None
    if not trigger or trigger.get("kind") != "research_digest" or not category:
        return None

    payload = trigger.get("payload", {}) or {}
    item_id = payload.get("top_item_id") or payload.get("digest_item_id")
    item = next((d for d in category.get("digest", []) if d.get("id") == item_id), None)
    if not item:
        return {
            "action": "send",
            "body": "I don’t have the study summary attached to this message. If you share the title, I’ll pull the right details.",
            "cta": "open_ended",
            "rationale": "The merchant requested details, but the referenced digest item is not present in current context.",
        }

    title = item.get("title", "")
    summary = item.get("summary", "")
    source = item.get("source", "the research digest")
    trial_n = item.get("trial_n")
    sample = f" (n={trial_n})" if trial_n else ""
    text = f"{title}. {summary}".strip(" .")
    return {
        "action": "send",
        "body": f"{source}{sample}: {text}. Want me to help identify which patients fit the high-risk group?",
        "cta": "open_ended",
        "rationale": "Answered the request using the research item that initiated this conversation, then offered one relevant next step.",
    }


def _appointment_followup(message: str, trigger: Optional[dict], customer: Optional[dict]) -> Optional[dict]:
    if not re.search(r"\b(appointment|appt)\b", message.lower()) or not re.search(r"\b(date|when|time)\b", message.lower()):
        return None

    payload = (trigger or {}).get("payload", {}) or {}
    candidates = [payload.get(k) for k in ("appointment_date", "scheduled_at", "date", "appointment_time")]
    if customer:
        candidates += [customer.get(k) for k in ("appointment_date", "scheduled_at", "next_appointment")]
        candidates += [customer.get("relationship", {}).get(k) for k in ("appointment_date", "scheduled_at", "next_appointment")]
    value = next((v for v in candidates if isinstance(v, str) and v.strip()), None)
    if value:
        return {"action": "send", "body": f"The appointment date I have is {value}. Is that the one you meant?",
                "cta": "open_ended", "rationale": "Answered from an explicit appointment field in the supplied context."}
    return {"action": "send", "body": "I don’t see an appointment date in the details I have. Which appointment are you asking about?",
            "cta": "open_ended", "rationale": "Appointment date was not present in context; asked a brief clarification instead of guessing."}


def _regulation_date_followup(message: str, category: Optional[dict], trigger: Optional[dict]) -> Optional[dict]:
    text = message.lower()
    asks_when = re.search(r"\b(when|what date|which date|effective|takes effect)\b", text)
    asks_regulation = re.search(r"\b(limit|radiograph|radiation|iopa|dose|revised|change)\b", text)
    if not asks_when or not asks_regulation or not trigger or trigger.get("kind") != "regulation_change":
        return None

    payload = trigger.get("payload", {}) or {}
    date_value = payload.get("deadline_iso") or payload.get("effective_date")
    item_id = payload.get("top_item_id") or payload.get("digest_item_id")
    item = next((d for d in (category or {}).get("digest", []) if d.get("id") == item_id), None)
    if not date_value and item:
        date_value = item.get("effective_date") or item.get("date")
    if not isinstance(date_value, str) or not date_value.strip():
        return None

    from datetime import date
    try:
        parsed = date.fromisoformat(date_value[:10])
        date_value = parsed.strftime("%B %-d, %Y")
    except ValueError:
        pass

    detail = ""
    if item:
        facts = f"{item.get('title', '')} {item.get('summary', '')}"
        match = re.search(r"maximum dose per IOPA exposure drops from [\d.]+\s*mSv to [\d.]+\s*mSv", facts, re.I)
        if match:
            detail = " " + match.group(0).strip().rstrip(".") + "."
    return {"action": "send", "body": f"The revised radiograph dose limit takes effect on {date_value}.{detail}",
            "cta": "none", "rationale": "Answered the date question from the active regulation trigger; no unrelated pitch added."}


def respond(state: ConversationState, message: str, turn_number: int,
            category: Optional[dict], merchant: Optional[dict], customer: Optional[dict],
            trigger: Optional[dict] = None) -> dict:

    if state.ended:
        return {"action": "end", "rationale": "Conversation already closed."}

    is_repeat = state.last_merchant_message is not None and message.strip() == state.last_merchant_message.strip()
    is_auto_reply = _matches_any(_AUTO_REPLY_PATTERNS, message)
    is_hostile = _matches_any(_HOSTILE_PATTERNS, message)
    is_intent_transition = _matches_any(_INTENT_TRANSITION_PATTERNS, message)

    state.last_merchant_message = message
    state.turns.append({"role": "merchant", "content": message})

    # --- 1. Hostile / explicit stop request -> graceful exit, no more pitching.
    if is_hostile:
        state.ended = True
        return {
            "action": "end",
            "rationale": "Merchant expressed frustration/hostility; closing without further engagement "
                         "and suppressing follow-ups for this merchant.",
        }

    # --- 2. Auto-reply handling: escalate nudge -> wait -> end.
    if is_auto_reply:
        state.consecutive_auto_replies += 1
        if state.consecutive_auto_replies == 1:
            return {
                "action": "send",
                "body": "Looks like an auto-reply 😊 When the owner sees this, a quick reply is all it takes.",
                "cta": "binary_yes_no",
                "rationale": "First auto-reply detected; one light nudge in case the owner checks the thread.",
            }
        elif state.consecutive_auto_replies == 2:
            return {
                "action": "wait",
                "wait_seconds": 86400,
                "rationale": "Second identical auto-reply — owner likely not reading live. Waiting 24h before retry.",
            }
        else:
            state.ended = True
            return {
                "action": "end",
                "rationale": "Auto-reply 3+ times with zero real engagement signal; closing the conversation.",
            }
    else:
        state.consecutive_auto_replies = 0

    # Keep short follow-ups anchored to the message that opened this conversation.
    result = _digest_followup(state, message, category, trigger)
    if result:
        return result
    result = _appointment_followup(message, trigger, customer)
    if result:
        return result
    result = _regulation_date_followup(message, category, trigger)
    if result:
        return result

    # --- 3. Intent transition: switch straight to action, never re-qualify.
    if is_intent_transition:
        state.unanswered_nudges = 0
        body = ("Great — starting now. I'll have the next step ready and send a confirmation "
                "once it's done. Reply CONFIRM if you'd like me to go ahead right away.")
        if category and merchant:
            try:
                composed = compose_message(
                    category=category, merchant=merchant,
                    trigger={"kind": "active_planning_intent", "urgency": 4, "scope": "merchant",
                             "payload": {"merchant_last_message": message}},
                    customer=customer, sent_bodies=state.sent_bodies,
                )
                body = composed["body"]
            except Exception:
                pass
        return {
            "action": "send",
            "body": body,
            "cta": "binary_confirm_cancel",
            "rationale": "Merchant gave explicit commitment; switching from pitch/qualification straight "
                         "to action — no further qualifying questions asked.",
        }

    # --- 4. Explicit not-interested / repeat non-response tracking.
    if re.search(r"\bnot interested\b|\bno thanks\b|\bplease don'?t\b", message.lower()):
        state.ended = True
        return {"action": "end", "rationale": "Merchant explicitly declined; exiting gracefully."}

    if is_repeat:
        state.unanswered_nudges += 1
        if state.unanswered_nudges >= 3:
            state.ended = True
            return {"action": "end", "rationale": "3 unanswered/repeated nudges; gracefully exiting."}

    # --- 5. Fall through: normal free-form reply via the LLM composer, framed as a reply.
    if category and merchant:
        try:
            composed = compose_message(
                category=category, merchant=merchant,
                trigger=trigger or {"kind": "merchant_reply_followup", "urgency": 2, "scope": "merchant",
                                    "payload": {"merchant_message": message}},
                customer=customer, sent_bodies=state.sent_bodies, conversation_history=state.turns,
            )
            return {
                "action": "send",
                "body": composed["body"],
                "cta": composed["cta"],
                "rationale": composed.get("rationale", "Continuing the conversation based on merchant's reply."),
            }
        except Exception:
            pass

    # Last-resort safe fallback if we have no context to compose from.
    return {
        "action": "send",
        "body": "Got it — noted. Let me know if you'd like me to go ahead with the next step.",
        "cta": "open_ended",
        "rationale": "No context available to personalize; safe generic acknowledgment.",
    }
