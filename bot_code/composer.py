"""
composer.py — the compose() implementation.

    compose_message(category, merchant, trigger, customer=None) -> dict

Routing: trigger.kind selects a short "framing" instruction (research-digest
framing vs recall-reminder framing vs perf-dip framing, etc.) that's spliced
into one shared prompt template. Everything else (voice, taboos, merchant
signals, offers, language) is assembled identically regardless of kind.

The LLM call is deterministic (temperature=0), served via Groq (OpenAI-compatible
API, using the `openai` SDK pointed at Groq's base_url). If no GROQ_API_KEY is
present, we fall back to a rule-based template composer so the bot never
crashes — this keeps /v1/tick within its 30s budget even in degraded mode.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

from validators import validate_and_fix

_client = None
GROQ_MODEL = os.environ.get("GROQ_MODEL", "gpt-4o-mini")


def _normalize_api_key(value: Optional[str]) -> str:
    """Remove paste artifacts; API provider keys are ASCII tokens without whitespace."""
    return "".join(char for char in (value or "").strip() if char.isascii() and not char.isspace())


def _get_client():
    """Lazily construct the LLM client (OpenAI-compatible). Returns None if unavailable."""
    global _client
    if _client is not None:
        return _client

    openai_key = _normalize_api_key(os.environ.get("OPENAI_API_KEY"))
    groq_key = _normalize_api_key(os.environ.get("GROQ_API_KEY"))
    gemini_key = _normalize_api_key(os.environ.get("GEMINI_API_KEY"))

    if openai_key:
        api_key = openai_key
        base_url = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
    elif groq_key:
        api_key = groq_key
        base_url = os.environ.get("LLM_BASE_URL", "https://api.groq.com/openai/v1")
    elif gemini_key:
        api_key = gemini_key
        base_url = os.environ.get("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    else:
        return None

    try:
        import openai
        _client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=25.0,
            max_retries=1,
        )
        return _client
    except Exception as e:
        print(f"[Composer] Error initializing LLM client: {e}")
        return None


# ---------------------------------------------------------------------------
# Trigger-kind routing: short "why now" framing hints for the prompt
# ---------------------------------------------------------------------------

TRIGGER_FRAMING = {
    "research_digest": "Lead with the single most relevant digest item for this merchant's patient/customer profile. Cite the source inline. Curiosity + reciprocity ('I'll pull it for you').",
    "regulation_change": "Compliance framing — state the deadline and what changes, plainly. No hype. Loss aversion is implicit (non-compliance risk), don't overstate it.",
    "cde_opportunity": "Low-urgency FYI framing — a training/CDE opportunity. Light touch, no CTA pressure.",
    "trend_movement": "Local trend framing — cite the specific delta_yoy number and segment. Frame as an opportunity, not an alarm.",
    "category_trend_movement": "Local trend framing — cite the specific delta_yoy number and segment. Frame as an opportunity, not an alarm.",
    "category_seasonal": "Seasonal shelf/service framing — name the specific seasonal shift and the concrete action (what to restock/promote).",
    "festival_upcoming": "Festival lead-time framing — name the festival, the exact days_until, and one concrete prep action for this category.",
    "competitor_opened": "Competitive-intel framing — name the competitor and distance factually, no fear-mongering. Frame as 'worth knowing', not a threat.",
    "perf_dip": "Loss-aversion framing — lead with the specific metric and % drop vs baseline. Offer one concrete next step, not just an alert.",
    "seasonal_perf_dip": "Reassurance framing — this dip is expected/seasonal. Say so explicitly so the merchant doesn't panic, then pivot to what stays useful this window (retention, not acquisition).",
    "perf_spike": "Positive reinforcement framing — name the metric, the % gain, and (if known) the likely driver. Ask if they want to double down on what's working.",
    "milestone_reached": "Celebratory but brief framing — name the exact milestone number and how close they are. Low-friction, no hard CTA needed.",
    "renewal_due": "Direct framing — state days_remaining and plan name plainly. Single binary CTA (renew now / questions first).",
    "winback_eligible": "Win-back framing — acknowledge the lapse/expiry honestly, lead with one concrete number (dip %, days), single low-friction CTA to re-engage.",
    "dormant_with_vera": "Re-engagement framing — light touch, reference the last topic if known, no guilt-tripping. One easy question to restart the thread.",
    "review_theme_emerged": "Review-pattern framing — name the theme, the occurrence count, and the trend direction. Frame as 'here's what I noticed', offer to help address it.",
    "active_planning_intent": "Momentum framing — the merchant already showed intent; respond with concrete specifics (numbers, options) that move planning forward. No re-qualifying.",
    "ipl_match_today": "Timely local-event framing — name the match/teams and why tonight specifically matters for footfall/orders.",
    "supply_alert": "Urgent, factual framing — state the alert plainly (molecule/batches), the concrete next action, no alarmism. This is the highest-urgency kind — be direct and brief.",
    "gbp_unverified": "Straightforward opportunity framing — name the estimated uplift and the concrete verification path.",
    "curious_ask_due": "Ask-the-merchant framing — a single open, specific question about their business this week (compulsion lever #7). No pitch, just genuine curiosity.",
    "recall_due": "Customer-facing recall framing — name time since last visit, the concrete open slots, the price. Multi-choice slot CTA is fine here.",
    "wedding_package_followup": "Customer-facing follow-up framing — reference the wedding date and days remaining, suggest the specific next-step program.",
    "trial_followup": "Customer-facing trial follow-up — reference the trial they took, offer the next concrete session slot.",
    "chronic_refill_due": "Customer-facing refill framing — name the molecule(s) and when stock runs out, confirm delivery to their saved address.",
    "customer_lapsed_soft": "Customer-facing soft win-back — light touch, reference their prior preference, one easy next step.",
    "customer_lapsed_hard": "Customer-facing win-back after longer lapse — acknowledge the gap honestly, lead with what's changed or a concrete incentive, single CTA.",
    "appointment_tomorrow": "Simple confirmation/reminder framing — date, time, one line only.",
}

DEFAULT_FRAMING = "Use the trigger payload's most specific, verifiable detail as the reason for messaging. Keep it short and give one clear next step."


def _framing_for(kind: str) -> str:
    return TRIGGER_FRAMING.get(kind, DEFAULT_FRAMING)


# ---------------------------------------------------------------------------
# CTA / send_as inference
# ---------------------------------------------------------------------------

_ACTION_KINDS = {"renewal_due", "recall_due", "chronic_refill_due", "appointment_tomorrow",
                  "supply_alert", "winback_eligible", "customer_lapsed_hard", "customer_lapsed_soft"}
_INFO_KINDS = {"research_digest", "regulation_change", "cde_opportunity", "trend_movement",
               "category_trend_movement", "milestone_reached", "perf_spike", "seasonal_perf_dip",
               "festival_upcoming", "review_theme_emerged"}


def _default_cta_for(kind: str) -> str:
    if kind == "recall_due":
        return "multi_choice_slot"
    if kind in _ACTION_KINDS:
        return "binary_yes_no"
    if kind in _INFO_KINDS:
        return "open_ended"
    return "open_ended"


def _send_as_for(trigger: dict) -> str:
    return "merchant_on_behalf" if trigger.get("scope") == "customer" else "vera"


# ---------------------------------------------------------------------------
# Prompt assembly
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are the composition engine for Vera, magicpin's WhatsApp merchant-assistant.
You write ONE outbound WhatsApp message given four structured contexts: category, merchant,
trigger, and (optionally) customer.

Hard rules:
- Never invent a fact, number, source, or competitor name that isn't present in the contexts given.
- Never include a URL.
- Exactly one call-to-action for an initial message. Prefer a single binary choice (e.g. "Reply YES
  / STOP") for action triggers; no forced CTA for pure-information triggers. A direct answer in an
  ongoing conversation may use cta="none" when no action is needed.
- Match the category's voice (tone, allowed vocabulary, taboo words) exactly — see taboo list.
- Match the merchant's/customer's language preference. If it includes Hindi, write natural
  Hindi-English code-mix (Devanagari not required, Roman Hindi is fine) — don't default to pure English.
- Anchor on the single most specific, verifiable fact available (a number, date, source, or headline).
- Before drafting, rank the available signals by urgency and relevance to this merchant's current category and performance; use only the best one, then select a supporting merchant fact if it strengthens that signal.
- For an initial message, lead with one real trigger and connect it to one relevant merchant or category fact when the context supplies one. Use an offer only if it is active on this merchant and fits the trigger. Never invent local search volume, discounts, dates, or benchmarks; avoid generic campaign asks. End with one low-effort CTA.
- No preamble ("I hope you're doing well..."), no re-introduction if conversation_history shows prior turns.
- Keep initial messages to 2-4 sentences and land the ask in the last sentence. Keep conversational
  replies as short as the answer allows.
- Use one or more compulsion levers: specificity, loss aversion, social proof, effort
  externalization, curiosity, reciprocity, asking the merchant a question, or a single binary CTA.
- If send_as is "merchant_on_behalf" (a customer-facing message), speak as the merchant's business,
  not as "Vera" — never mention Vera by name to a customer.
- For a reply, read the whole conversation and the active trigger before answering. Answer the
  merchant's latest question directly using supplied facts. Do not change topics, introduce an
  unrelated offer, or ask the merchant to repeat information already in context. If a fact is
  missing, say what is missing and ask one focused clarification. Only suggest a next step after
  answering the question, and only when it follows naturally from the current topic.
- When continuing an existing conversation, the merchant's latest message takes priority over the
  original trigger framing. Do not resend or paraphrase the opening pitch as a reply. For a simple
  factual question, answer in one short sentence and use cta="none"; do not append a renewal pitch,
  urgency reminder, or another question.
- If asked who you are, identify yourself as Vera, magicpin's merchant assistant, in one short
  sentence. If asked the business/clinic name, use merchant identity.name exactly as supplied.
- An explicit language request in the conversation (for example, "write in English") overrides
  the merchant's default language list and remains in effect for later turns in that conversation.

Respond ONLY with a JSON object with exactly these keys:
{
  "body": "<the whatsapp message>",
  "cta": "<one of: binary_yes_no, multi_choice_slot, binary_confirm_cancel, open_ended, none>",
  "rationale": "<1-2 sentences: why this message, what it should achieve>"
}
No markdown fences, no extra text."""


def _truncate(obj: Any, limit: int = 6000) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + "...<truncated>"


def _build_user_prompt(category: dict, merchant: dict, trigger: dict, customer: Optional[dict],
                       conversation_history: Optional[list[dict]] = None) -> str:
    kind = trigger.get("kind", "")
    identity = merchant.get("identity", {})
    voice = category.get("voice", {})

    # Resolve the digest item the trigger points at, if any (research_digest / cde_opportunity / etc.)
    payload = trigger.get("payload", {}) or {}
    top_item_id = payload.get("top_item_id") or payload.get("digest_item_id")
    resolved_digest_item = None
    if top_item_id:
        for item in category.get("digest", []):
            if item.get("id") == top_item_id:
                resolved_digest_item = item
                break

    active_offers = [o for o in merchant.get("offers", []) if o.get("status") == "active"]

    # Preserve an explicit language choice across the whole thread. The latest message may not
    # repeat "write in English", but the user should not have to ask on every turn.
    requested_language = None
    for turn in conversation_history or []:
        if turn.get("role") != "merchant":
            continue
        text = str(turn.get("content", ""))
        match = re.search(
            r"\b(?:write|reply|respond|speak)\s+(?:to me\s+)?in\s+(English|Hindi|Marathi|Tamil|Telugu|Kannada)\b",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            requested_language = match.group(1).capitalize()

    lines = [
        f"=== TRIGGER (why we are messaging right now) ===",
        f"kind: {kind}",
        f"urgency (1-5): {trigger.get('urgency')}",
        f"framing instruction: {_framing_for(kind)}",
        f"trigger payload: {_truncate(payload)}",
    ]
    if resolved_digest_item:
        lines.append(f"resolved digest item (use this, don't re-derive): {_truncate(resolved_digest_item)}")
    if conversation_history:
        lines += ["", "=== CURRENT CONVERSATION (oldest to newest) ===",
                  _truncate(conversation_history[-12:], limit=5000),
                  "The latest merchant message is a reply in this conversation, not a new topic."]
        if requested_language:
            lines.append(f"Active language preference explicitly requested in this thread: {requested_language}.")

    lines += [
        "",
        "=== CATEGORY CONTEXT ===",
        f"slug: {category.get('slug')}",
        f"voice: tone={voice.get('tone')}, register={voice.get('register')}, code_mix={voice.get('code_mix')}",
        f"vocab_allowed: {voice.get('vocab_allowed', [])}",
        f"vocab_taboo (never use these words/phrases): {voice.get('vocab_taboo', [])}",
        f"peer_stats: {_truncate(category.get('peer_stats', {}))}",
        f"offer_catalog (only reference offers actually active on the merchant, listed below): {_truncate(category.get('offer_catalog', []))}",
        "",
        "=== MERCHANT CONTEXT ===",
        f"name: {identity.get('name')}  owner_first_name: {identity.get('owner_first_name')}",
        f"locality/city: {identity.get('locality')}, {identity.get('city')}",
        f"languages: {identity.get('languages')}",
        f"subscription: {_truncate(merchant.get('subscription', {}))}",
        f"performance (30d): {_truncate(merchant.get('performance', {}))}",
        f"active offers: {_truncate([o.get('title') for o in active_offers])}",
        f"customer_aggregate: {_truncate(merchant.get('customer_aggregate', {}))}",
        f"signals: {merchant.get('signals', [])}",
        f"review_themes: {_truncate(merchant.get('review_themes', []))}",
        f"recent conversation_history (last turns, don't re-introduce yourself if non-empty): {_truncate(merchant.get('conversation_history', [])[-4:])}",
    ]

    if customer:
        c_identity = customer.get("identity", {})
        lines += [
            "",
            "=== CUSTOMER CONTEXT (this message goes to the merchant's customer, not the merchant) ===",
            f"name: {c_identity.get('name')}",
            f"language_pref: {c_identity.get('language_pref')}",
            f"relationship: {_truncate(customer.get('relationship', {}))}",
            f"state: {customer.get('state')}",
            f"preferences: {_truncate(customer.get('preferences', {}))}",
            f"consent scope (only reference topics within this scope): {customer.get('consent', {}).get('scope', [])}",
            "NOTE: send_as must be merchant_on_behalf — write as the merchant's business, never mention Vera.",
        ]

    lines += [
        "",
        f"Suggested cta shape if you have no better fit: {_default_cta_for(kind)}",
    ]
    if conversation_history:
        latest_merchant_message = next(
            (str(turn.get("content", "")) for turn in reversed(conversation_history)
             if turn.get("role") == "merchant"),
            "",
        )
        lines += [
            "=== TASK FOR THIS TURN ===",
            f"Answer this latest merchant message: {_truncate(latest_merchant_message, limit=600)}",
            "First decide what the merchant is asking from the full thread. Then answer that request "
            "directly using the active trigger and merchant identity/account facts above.",
            "Do not repeat the original outbound message. A factual answer needs no CTA (set cta to "
            "none) unless the merchant explicitly asks to take an action.",
        ]
        if requested_language:
            lines.append(f"Write this and all later replies in {requested_language}, unless the merchant changes it.")
    else:
        lines.append("Compose the single best next WhatsApp message now.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Fallback (no LLM available) — deterministic template composer
# ---------------------------------------------------------------------------

def _fallback_followup(merchant: dict, trigger: dict, customer: Optional[dict],
                       conversation_history: list[dict]) -> Optional[dict]:
    """Answer common follow-ups from supplied context when the LLM is unavailable."""
    latest = next((str(turn.get("content", "")) for turn in reversed(conversation_history)
                   if turn.get("role") == "merchant"), "").strip()
    if not latest:
        return None

    text = latest.lower().strip(" ?.!\t")
    payload = trigger.get("payload", {}) or {}
    identity = merchant.get("identity", {}) or {}
    name = identity.get("owner_first_name") or identity.get("name") or "there"

    def find_value(objects: list[dict], keys: tuple[str, ...]):
        for obj in objects:
            for key in keys:
                value = obj.get(key)
                if value not in (None, "", []):
                    return value
        return None

    def render_slots(slots: list) -> str:
        labels = [s.get("label") or s.get("date_time") or s.get("datetime")
                  for s in slots if isinstance(s, dict)]
        labels = [str(label) for label in labels if label]
        return " or ".join(labels)

    if re.search(r"\b(who are you|your name|what is your name)\b", text):
        return {"body": "I’m Vera, magicpin’s merchant assistant.", "cta": "none",
                "rationale": "Answered the merchant's identity question directly."}

    if re.search(r"\b(clinic|business|shop|merchant) name\b|\bwhat is the name\b", text):
        business_name = identity.get("name")
        if business_name:
            return {"body": str(business_name), "cta": "none",
                    "rationale": "Answered using the merchant identity in context."}
        return {"body": "I don’t have the business name in the context I received.", "cta": "none",
                "rationale": "The requested identity detail is not present in context."}

    if re.search(r"\b(amount|price|cost|fee)\b", text):
        subscription = merchant.get("subscription", {}) or {}
        amount = find_value([payload, subscription],
                            ("renewal_amount", "amount", "price", "fee", "plan_price"))
        if amount is not None:
            return {"body": f"The amount is {amount}.", "cta": "none",
                    "rationale": "Answered the amount question from supplied account or trigger data."}
        return {"body": "I don’t see an amount in the details I received.", "cta": "none",
                "rationale": "No amount was supplied in the active context."}

    if re.search(r"\b(slot|available time|appointment time)\b", text):
        slots = payload.get("available_slots") or payload.get("slots") or []
        slot_text = render_slots(slots) if isinstance(slots, list) else ""
        if slot_text:
            return {"body": f"The available slots are {slot_text}.", "cta": "none",
                    "rationale": "Listed the available slots from the active trigger."}
        return {"body": "I don’t have any appointment slots in the details I received.", "cta": "none",
                "rationale": "No appointment slots were supplied in the active context."}

    if re.search(r"\b(where|location|address)\b", text):
        location = find_value([identity], ("address", "locality", "city"))
        if location:
            return {"body": f"The location I have is {location}.", "cta": "none",
                    "rationale": "Answered from the merchant's supplied location."}
        return {"body": "I don’t have a location in the details I received.", "cta": "none",
                "rationale": "No location was supplied in the active context."}

    if re.search(r"\b(when|what date|which date|how many days|how long)\b", text):
        due_date = find_value([payload, merchant.get("subscription", {}) or {}],
                              ("due_date", "deadline", "effective_date", "effective_from",
                               "changed_on", "appointment_date", "date", "days_remaining",
                               "days_until"))
        if due_date is not None:
            unit = "days" if isinstance(due_date, (int, float)) else ""
            return {"body": f"{due_date}{(' ' + unit) if unit else ''}.", "cta": "none",
                    "rationale": "Answered the timing question from supplied trigger/account data."}
        return {"body": "I don’t see a date or timing detail in the context I received.", "cta": "none",
                "rationale": "No date or timing detail was supplied in the active context."}

    if re.search(r"\b(details?|more information|explain)\b", text):
        facts = [f"{key.replace('_', ' ')}: {value}" for key, value in payload.items()
                 if value not in (None, "", [], {}) and not key.endswith("_id")]
        if facts:
            return {"body": f"Here are the details I have: {'; '.join(facts[:5])}.", "cta": "none",
                    "rationale": "Summarized only facts present in the active trigger."}
        return {"body": "I don’t have additional details beyond the message already sent.", "cta": "none",
                "rationale": "The active context contains no further details."}

    # Do not replay the opening alert for acknowledgements, corrections, or
    # statements that do not ask a question.
    if not re.search(r"\?", latest) and not re.search(r"\b(what|when|where|who|which|how|why|can you|could you|tell me)\b", text):
        return {"body": f"Got it, {name}.", "cta": "none",
                "rationale": "Acknowledged the merchant without repeating the opening trigger."}
    return None


def _fallback_compose(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None,
                      reason: str = "no LLM configured",
                      conversation_history: Optional[list[dict]] = None) -> dict:
    if conversation_history:
        followup = _fallback_followup(merchant, trigger, customer, conversation_history)
        if followup:
            return followup

    identity = merchant.get("identity", {})
    name = identity.get("owner_first_name") or identity.get("name", "there")
    kind = trigger.get("kind", "")
    payload = trigger.get("payload", {}) or {}
    active_offers = [offer for offer in (merchant.get("offers") or [])
                     if offer.get("status") == "active"]
    active_offer_title = next((offer.get("title") for offer in active_offers
                               if offer.get("title")), None)

    def digest_item_for_payload():
        item_id = payload.get("top_item_id") or payload.get("digest_item_id")
        return next((item for item in category.get("digest", [])
                     if item.get("id") == item_id), None)

    def deadline():
        return payload.get("deadline_iso") or payload.get("deadline") or payload.get("effective_date")

    if kind in ("research_digest", "regulation_change", "cde_opportunity"):
        item = digest_item_for_payload()
        if item:
            title = item.get("title", "")
            source = item.get("source")
            date = deadline()
            if kind == "regulation_change" and date:
                body = f"{name}, {title} takes effect {date}. Want the compliance summary?"
            else:
                citation = f" ({source})" if source else ""
                body = f"{name}, {title}{citation}. Want the key takeaway for your business?"
        else:
            # No digest payload arrived, so avoid making up a headline or claim.
            body = f"{name}, I have a {kind.replace('_', ' ')} item for your {category.get('display_name', 'business')}. Want me to pull the details?"
    elif kind == "supply_alert":
        molecule = payload.get("molecule")
        batches = payload.get("affected_batches", [])
        manufacturer = payload.get("manufacturer")
        if molecule and batches:
            batch_text = ", ".join(str(batch) for batch in batches)
            maker_text = f" from {manufacturer}" if manufacturer else ""
            noun = "batch" if len(batches) == 1 else "batches"
            body = (f"{name}, recall alert: {molecule} {noun} {batch_text}{maker_text}. "
                    "Please remove them from stock and reply YES once done.")
        else:
            body = f"{name}, there’s a supply alert for your pharmacy. Want the exact affected items?"
    elif kind == "gbp_unverified":
        path = payload.get("verification_path")
        uplift = payload.get("estimated_uplift_pct")
        uplift_text = f" The estimated visibility uplift is {uplift * 100:.0f}%." if isinstance(uplift, (int, float)) else ""
        path_text = f" The listed verification options are {str(path).replace('_', ' or ')}." if path else ""
        body = f"{name}, your business listing is still unverified.{uplift_text}{path_text} Want the verification steps?"
    elif kind == "review_theme_emerged":
        theme = str(payload.get("theme", "customer feedback")).replace("_", " ")
        count = payload.get("occurrences_30d")
        trend = payload.get("trend")
        evidence = f" in {count} reviews over 30 days" if isinstance(count, int) else ""
        direction = f"; the trend is {trend}" if trend else ""
        body = f"{name}, {theme}{evidence}{direction}. Want one practical fix to review?"
    elif kind == "ipl_match_today":
        match = payload.get("match")
        venue = payload.get("venue")
        time = payload.get("match_time_iso")
        if match:
            when = f" at {time}" if time else " tonight"
            place = f" at {venue}" if venue else ""
            body = f"{name}, {match}{when}{place}. Want a match-day plan for your restaurant?"
        else:
            body = f"{name}, there’s a local match today. Want a match-day plan for your restaurant?"
    elif kind == "category_seasonal":
        trends = payload.get("trends", [])
        selected = next((m for item in trends
                         if (m := re.match(r"(.+?)_demand_\+(\d+)", str(item)))), None)
        if selected:
            service, increase = selected.groups()
            body = f"{name}, seasonal demand for {service.replace('_', ' ')} is up {increase}%. Want to review your stock or listing?"
        else:
            body = f"{name}, seasonal demand has shifted in your category. Want the specific changes to check?"
    elif kind == "recall_due" and customer:
        c_name = customer.get("identity", {}).get("name", "there")
        slots = payload.get("available_slots", [])
        slot_text = " or ".join(s.get("label", "") for s in slots[:2]) if slots else "a slot that works for you"
        due = f" by {payload['due_date']}" if payload.get("due_date") else ""
        body = f"Hi {c_name}, your {str(payload.get('service_due', 'next visit')).replace('_', ' ')} is due{due}. We have {slot_text} open; which works for you?"
    elif kind in ("perf_dip", "seasonal_perf_dip"):
        metric = payload.get("metric", "your numbers")
        pct = payload.get("delta_pct")
        window = payload.get("window")
        period = f" over {window}" if window else " this week"
        if isinstance(pct, (int, float)):
            baseline = payload.get("vs_baseline")
            baseline_text = f" (baseline {baseline})" if baseline is not None else ""
            hook = f"{name}, {metric} dropped {abs(pct)*100:.0f}%{period}{baseline_text}."
        else:
            hook = f"{name}, noticed a dip in {metric}{period}."
        if active_offer_title:
            body = f"{hook} Want to test your active {active_offer_title} to help bring it back up?"
        else:
            body = f"{hook} Want me to check the strongest next step?"
    elif kind == "perf_spike":
        metric = payload.get("metric")
        pct = payload.get("delta_pct")
        if metric and isinstance(pct, (int, float)):
            window = f" over {payload['window']}" if payload.get("window") else ""
            driver = f"; possibly driven by {str(payload['likely_driver']).replace('_', ' ')}" if payload.get("likely_driver") else ""
            body = f"{name}, {metric} is up {abs(pct)*100:.0f}%{window}{driver}. Want to build on what’s working?"
        else:
            body = f"{name}, one of your business metrics is up. Want me to show you the exact change?"
    elif kind == "renewal_due":
        days = payload.get("days_remaining")
        amount = payload.get("renewal_amount") or payload.get("amount")
        plan = (merchant.get("subscription") or {}).get("plan_name") or payload.get("plan_name") or payload.get("plan")
        details = f"{plan} renews" if plan else "your plan renews"
        if days is not None:
            details += f" in {days} days"
        if amount is not None:
            details += f" for ₹{amount}"
        body = f"{name}, {details}. Want to review renewal?"
    elif kind == "active_planning_intent":
        topic = str(payload.get("intent_topic", "your idea")).replace("_", " ")
        body = f"{name}, let’s shape the {topic} you mentioned. Want me to draft the first version?"
    elif kind == "competitor_opened":
        competitor = payload.get("competitor_name")
        distance = payload.get("distance_km")
        offer = payload.get("their_offer")
        if competitor and distance is not None:
            detail = f"{competitor} opened {distance} km away"
            if offer:
                detail += f" and lists {offer}"
            body = f"{name}, {detail}. Want to review how your listing compares?"
        else:
            body = f"{name}, a competitor update came in for your area. Want the specific details?"
    elif kind == "festival_upcoming":
        festival = payload.get("festival")
        days = payload.get("days_until")
        date = payload.get("date")
        if festival:
            timing = f" in {days} days" if days is not None else (f" on {date}" if date else "")
            body = f"{name}, {festival}{timing} is a useful planning window for your {category.get('display_name', 'business')}. Want one prep idea?"
        else:
            body = f"{name}, a relevant festival is coming up. Want one category-specific prep idea?"
    elif kind == "milestone_reached":
        metric = str(payload.get("metric", "milestone")).replace("_", " ")
        current = payload.get("value_now")
        goal = payload.get("milestone_value")
        if isinstance(current, (int, float)) and isinstance(goal, (int, float)):
            body = f"{name}, you’re at {current} {metric}; the {goal} milestone is {max(goal - current, 0)} away. Want a simple plan to reach it?"
        else:
            body = f"{name}, you’re close to a business milestone. Want the exact progress and next step?"
    elif kind == "winback_eligible":
        days = payload.get("days_since_expiry")
        lapsed = payload.get("lapsed_customers_added_since_expiry")
        details = []
        if days is not None:
            details.append(f"your plan expired {days} days ago")
        if lapsed is not None:
            details.append(f"{lapsed} lapsed customers were added since")
        detail = "; ".join(details) or "your account is eligible to re-engage"
        body = f"{name}, {detail}. Want to review the win-back option?"
    elif kind == "customer_lapsed_hard" and customer:
        c_name = customer.get("identity", {}).get("name", "there")
        days = payload.get("days_since_last_visit")
        focus = payload.get("previous_focus")
        detail = f"we haven’t seen you in {days} days" if days is not None else "it’s been a while"
        interest = f" and your earlier interest in {str(focus).replace('_', ' ')}" if focus else ""
        body = f"Hi {c_name}, {detail}{interest}. Would you like to see what’s new?"
    elif kind == "wedding_package_followup" and customer:
        c_name = customer.get("identity", {}).get("name", "there")
        days = payload.get("days_to_wedding")
        date = payload.get("wedding_date")
        step = str(payload.get("next_step_window_open", "next step")).replace("_", " ")
        when = f"in {days} days" if days is not None else (f"on {date}" if date else "")
        body = f"Hi {c_name}, your wedding is {when}; the {step} window is open. Want to plan that next?"
    elif kind == "trial_followup" and customer:
        c_name = customer.get("identity", {}).get("name", "there")
        slots = payload.get("next_session_options", [])
        slot = slots[0].get("label") if slots and isinstance(slots[0], dict) else None
        if slot:
            body = f"Hi {c_name}, after your trial on {payload.get('trial_date', 'your recent trial')}, the next session is open for {slot}. Shall I reserve it?"
        else:
            body = f"Hi {c_name}, would you like to book the next session after your trial?"
    elif kind == "chronic_refill_due" and customer:
        c_name = customer.get("identity", {}).get("name", "there")
        molecules = payload.get("molecule_list", [])
        stock_out = payload.get("stock_runs_out_iso")
        medicines = ", ".join(str(molecule) for molecule in molecules) or "your regular medicines"
        timing = f" before stock runs out on {stock_out}" if stock_out else ""
        address = " to your saved address" if payload.get("delivery_address_saved") else ""
        body = f"Hi {c_name}, your {medicines} refill is due{timing}. Should we arrange delivery{address}?"
    elif kind == "appointment_tomorrow" and customer:
        c_name = customer.get("identity", {}).get("name", "there")
        appointment = payload.get("appointment_date") or payload.get("date")
        time = payload.get("appointment_time") or payload.get("time")
        when = " ".join(str(part) for part in (appointment, time) if part)
        body = f"Hi {c_name}, confirming your appointment{(' for ' + when) if when else ' for tomorrow'}. Can you still make it?"
    elif kind == "dormant_with_vera":
        topic = payload.get("last_topic")
        if topic:
            body = f"{name}, last time we discussed {str(topic).replace('_', ' ')}. Would you like to pick that up?"
        else:
            body = f"{name}, what would be most useful to work on for your {category.get('display_name', 'business')} this week?"
    elif kind == "curious_ask_due":
        body = f"{name}, which service would you most like to get more bookings for this week?"
    elif kind in ("category_trend_movement", "trend_movement"):
        query = payload.get("query") or payload.get("search_term") or payload.get("service")
        locality = payload.get("locality") or identity.get("locality")
        count = payload.get("search_count") or payload.get("searches") or payload.get("people_searching")
        delta = payload.get("delta_yoy") or payload.get("delta_pct")
        if query and count is not None:
            area = f" in {locality}" if locality else " nearby"
            if active_offer_title:
                body = f"{name}, {count} people{area} searched for {query}. Should we put your active {active_offer_title} in front of them?"
            else:
                body = f"{name}, {count} people{area} searched for {query}. Want to draft an offer for that demand?"
        elif query and isinstance(delta, (int, float)):
            pct = abs(delta * 100) if abs(delta) <= 1 else abs(delta)
            direction = "up" if delta >= 0 else "down"
            body = f"{name}, demand for {query} is {direction} {pct:.0f}% in the available trend data. Want to plan around it?"
        else:
            body = f"{name}, I have a local demand signal for your category but no search count or service name. Want me to fetch the full breakdown?"
    else:
        # Only surface a real merchant offer when one is active; never borrow a
        # category catalog offer and imply the merchant is running it.
        body = f"{name}, I have a {kind.replace('_', ' ')} update for your {category.get('display_name', 'business')}. Want the specific details?"

    return {
        "body": body,
        "cta": _default_cta_for(kind),
        "rationale": f"fallback template composer ({reason})",
    }


# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------

def compose_message(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None,
                     sent_bodies: Optional[list[str]] = None,
                     conversation_history: Optional[list[dict]] = None) -> dict:
    kind = trigger.get("kind", "")
    send_as = _send_as_for(trigger)

    client = _get_client()
    if client is None:
        result = _fallback_compose(category, merchant, trigger, customer,
                                   reason="no LLM configured: set OPENAI_API_KEY",
                                   conversation_history=conversation_history)
    else:
        user_prompt = _build_user_prompt(category, merchant, trigger, customer, conversation_history)
        llm_data, err_msg = _call_llm(client, user_prompt)
        if llm_data is None:
            result = _fallback_compose(category, merchant, trigger, customer,
                                       reason=f"LLM call failed: {err_msg}",
                                       conversation_history=conversation_history)
        else:
            result = llm_data

    result = validate_and_fix(
        result,
        category=category,
        merchant=merchant,
        customer=customer,
        sent_bodies=sent_bodies or [],
        default_cta=_default_cta_for(kind),
    )

    identity = merchant.get("identity", {})
    template_params = [identity.get("owner_first_name") or identity.get("name", ""), result["body"]]

    return {
        "body": result["body"],
        "cta": result["cta"],
        "send_as": send_as,
        "template_name": f"vera_{kind or 'generic'}_v1",
        "template_params": template_params,
        "rationale": result.get("rationale", ""),
    }


def _call_llm(client, user_prompt: str) -> tuple[Optional[dict], Optional[str]]:
    import logging as _logging
    _log = _logging.getLogger("vera_composer")
    try:
        resp = client.chat.completions.create(
            model=GROQ_MODEL,
            max_tokens=500,
            temperature=0,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            response_format={"type": "json_object"},
        )
        text = resp.choices[0].message.content or ""
        text = text.strip()
        # Strip markdown code fences if model wraps output
        text = re.sub(r"^```(json)?\s*|```\s*$", "", text, flags=re.MULTILINE).strip()
        # Extract first JSON object if there's surrounding prose
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            text = m.group(0)
        if not text:
            err = f"empty output from model {GROQ_MODEL}"
            _log.error("[Composer] %s", err)
            return None, err
        data = json.loads(text)
        if "body" not in data:
            err = f"JSON missing 'body' key: {data}"
            _log.warning("[Composer] %s", err)
            return None, err
        return data, None
    except Exception as e:
        err = f"{type(e).__name__}: {getattr(e, 'body', str(e))}"
        _log.error("[Composer] LLM call failed: %s", err)
        return None, err
