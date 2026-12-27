"""Meta's Template Library: utility templates Meta wrote and already approved (28-Nov-2026, the owner: a template library
"the way AiSensy or other businesses does").

    browse                one page of the library, each item also carried as our `components` so the app can show it
    button_inputs         what a library template's buttons still need from the business (a website, a phone number)
    create_from_library   submit one to the workspace's account under the business's own name

A library template's words are fixed: only the variables change when it is sent. Meta files it as UTILITY and, because it
is pre-approved, its check is quick. Live test 28-Nov-2026: Meta answered PENDING, not APPROVED, so never promise "live at once".
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Optional

from psycopg2.extras import Json

from prism_wa import templates
from prism_wa.graph import Graph, GraphError
from prism_wa.jobs import utcnow
from prism_wa.templates import Issue, TemplateInvalid, TemplateLimit, TemplateRejected
from prism_wa.vault import Vault

# Meta's docs list 4 topics and 2 industries, but the live library (28-Nov-2026) has many more (EVENT_REMINDER, ACCOUNT_UPDATES,
# PUBLIC_SAFETY, AI_AGENTS...). So the topics shown are read from the templates themselves, and a filter value is only checked
# for shape, never against a fixed list.
ENUM_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MAX_PAGES = 10
NEEDS_INPUT = ("URL", "PHONE_NUMBER")
PHONE_RE = re.compile(r"^\+[1-9]\d{6,14}$")
URL_RE = re.compile(r"^https?://[^\s]+$")
VARIABLE_RE = re.compile(r"\{\{\s*\d+\s*\}\}")


def _words(value: str) -> str:
    return str(value or "").replace("_", " ").capitalize()


def to_components(item: dict) -> list:
    """The library item in the shape our own templates use, so the app's preview and the send screen can read it."""
    comps = []
    if item.get("header"):
        comps.append({"type": "HEADER", "format": "TEXT", "text": str(item["header"])})
    body = {"type": "BODY", "text": str(item.get("body") or "")}
    params = [str(p) for p in item.get("body_params") or []]
    if params:
        body["example"] = {"body_text": [params]}
    comps.append(body)
    if item.get("footer"):
        comps.append({"type": "FOOTER", "text": str(item["footer"])})
    buttons = []
    for b in item.get("buttons") or []:
        kind = str(b.get("type") or "").upper()
        one = {"type": kind, "text": str(b.get("text") or "")}
        if kind == "URL" and b.get("url"):
            one["url"] = str(b["url"])
        if kind == "PHONE_NUMBER" and b.get("phone_number"):
            one["phone_number"] = str(b["phone_number"])
        buttons.append(one)
    if buttons:
        comps.append({"type": "BUTTONS", "buttons": buttons})
    return comps


def _buttons(item: dict) -> list:
    """Meta's raw `buttons`, or (for an item the app sends back) the BUTTONS component made from them."""
    if item.get("buttons"):
        return list(item["buttons"])
    for c in item.get("components") or []:
        if isinstance(c, dict) and c.get("type") == "BUTTONS":
            return list(c.get("buttons") or [])
    return []


def button_inputs(item: dict) -> list:
    """The buttons the business must fill in before submitting: [{"index", "type", "text"}]."""
    return [{"index": i, "type": str(b.get("type") or "").upper(), "text": str(b.get("text") or "")}
            for i, b in enumerate(_buttons(item)) if isinstance(b, dict) and str(b.get("type") or "").upper() in NEEDS_INPUT]


def _present(item: dict) -> dict:
    industry = item.get("industry") or []
    industry = [industry] if isinstance(industry, str) else list(industry)
    return {"name": str(item.get("name") or ""), "title": _words(item.get("usecase") or item.get("name")),
            "language": str(item.get("language") or "en_US"), "category": str(item.get("category") or "UTILITY").upper(),
            "topic": str(item.get("topic") or ""), "topic_label": _words(item.get("topic")),
            "usecase": str(item.get("usecase") or ""), "industries": [str(x) for x in industry],
            "components": to_components(item), "button_inputs": button_inputs(item), "source": "meta"}


def browse(graph: Graph, token: str, *, search: str = "", topic: str = "", usecase: str = "", industry: str = "",
           language: str = "en_US", after: str = "") -> dict:
    """Meta's library, ready for the app: every page (up to MAX_PAGES) unless `after` asks for one page from there.
    A topic / use case / industry that is not an UPPER_CASE word is refused before Meta is asked."""
    topic, usecase, industry = (str(v or "").upper() for v in (topic, usecase, industry))
    for label, value in (("topic", topic), ("usecase", usecase), ("industry", industry)):
        if value and not ENUM_RE.match(value):
            raise ValueError("%s must be a word like ORDER_MANAGEMENT" % label)
    items, cursor, pages = [], after, 0
    while True:
        reply = graph.template_library(token, search=str(search or "")[:100], topic=topic, usecase=usecase, industry=industry,
                                       language=language or "en_US", after=cursor)
        items += [_present(i) for i in reply.get("data") or [] if isinstance(i, dict) and i.get("name") and i.get("body")]
        pages += 1
        paging = reply.get("paging") or {}
        cursor = (paging.get("cursors") or {}).get("after") if paging.get("next") else None
        if not cursor or after or pages >= MAX_PAGES:
            break
    topics = sorted({i["topic"] for i in items if i["topic"]})
    industries = sorted({x for i in items for x in i["industries"]})
    return {"library": items, "after": cursor, "topics": [{"key": t, "label": _words(t)} for t in topics],
            "industries": [{"key": x, "label": _words(x)} for x in industries]}


def check_inputs(item: dict, given: list) -> list:
    """Meta's `library_template_button_inputs` from what the business typed, one per button that needs it. Raises
    TemplateInvalid naming the button when one is missing or malformed."""
    by_index = {int(g.get("index")): g for g in given or [] if isinstance(g, dict) and str(g.get("index", "")).lstrip("-").isdigit()}
    out, problems = [], []
    for need in button_inputs(item):
        g = by_index.get(need["index"]) or {}
        label = need["text"] or need["type"].lower()
        if need["type"] == "URL":
            url = str(g.get("url") or "").strip()
            if not URL_RE.match(url):
                problems.append(Issue("error", "button_url", 'The "%s" button needs a web address starting with https://.' % label, "buttons"))
                continue
            entry = {"type": "URL", "url": {"base_url": url}}
            if VARIABLE_RE.search(url):
                example = str(g.get("example") or "").strip()
                if not URL_RE.match(example):
                    problems.append(Issue("error", "button_url_example", 'The "%s" button\'s address changes per message, so give one'
                                          ' full example address.' % label, "buttons"))
                    continue
                entry["url"]["url_suffix_example"] = example
            out.append(entry)
        else:
            phone = re.sub(r"[\s()-]", "", str(g.get("phone_number") or ""))
            if not PHONE_RE.match(phone):
                problems.append(Issue("error", "button_phone", 'The "%s" button needs a phone number with the country code,'
                                      ' such as +919876543210.' % label, "buttons"))
                continue
            out.append({"type": "PHONE_NUMBER", "phone_number": phone})
    if problems:
        raise TemplateInvalid(problems)
    return out


def create_from_library(conn, *, graph: Graph, vault: Vault, tenant_id, waba_row_id, name: str, item: dict, inputs: list,
                        now: Optional[datetime] = None) -> dict:
    """Record the template, submit it to Meta by its library name, record Meta's answer. Same rules as a template written
    by hand: a valid unused name, at most CREATED_PER_HOUR an hour, and a refusal kept as a DRAFT with Meta's reason."""
    now = now or utcnow()
    language = str(item.get("language") or "en_US")
    if not templates.NAME_RE.match(name or ""):
        raise TemplateInvalid([Issue("error", "bad_name", "The name may only use lowercase letters, numbers and underscores.", "name")])
    if not item.get("name"):
        raise TemplateInvalid([Issue("error", "no_library_name", "Choose a template from Meta's library.", "library")])
    button_inputs_meta = check_inputs(item, inputs)
    components = item.get("components") or to_components(item)
    try:
        with conn.cursor() as cur:
            meta_waba, token = templates._waba_token(cur, vault, tenant_id, waba_row_id)
            cur.execute("select count(*) from templates where waba_id = %s and created_at > %s", (waba_row_id, now - timedelta(hours=1)))
            if cur.fetchone()[0] >= templates.CREATED_PER_HOUR:
                raise TemplateLimit("Meta allows %d new templates per hour per account; try again later." % templates.CREATED_PER_HOUR)
            cur.execute("select id, status from templates where waba_id = %s and name = %s and language = %s", (waba_row_id, name, language))
            existing = cur.fetchone()
            if existing and existing[1] not in ("DRAFT", "REJECTED"):
                raise TemplateInvalid([Issue("error", "exists", "A template with this name and language already exists (%s)."
                                             " Choose another name." % existing[1], "name")])
            if existing:
                template_id = existing[0]
                cur.execute("update templates set category = 'UTILITY', components = %s, status = 'DRAFT', reject_reason = null"
                            " where id = %s", (Json(components), template_id))
            else:
                cur.execute("insert into templates (tenant_id, waba_id, name, language, category, components)"
                            " values (%s, %s, %s, %s, 'UTILITY', %s) returning id", (tenant_id, waba_row_id, name, language, Json(components)))
                template_id = cur.fetchone()[0]
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    payload = {"name": name, "language": language, "category": "UTILITY", "library_template_name": str(item["name"])}
    if button_inputs_meta:
        payload["library_template_button_inputs"] = button_inputs_meta
    try:
        reply = graph.create_template(token, meta_waba, payload)
    except GraphError as exc:
        with conn.cursor() as cur:
            cur.execute("update templates set last_error = %s where id = %s", (Json(exc.as_dict()), template_id))
        conn.commit()
        raise TemplateRejected(exc) from exc
    status = str(reply.get("status") or "PENDING").upper()
    with conn.cursor() as cur:
        cur.execute("update templates set meta_id = %s, status = %s, last_error = null where id = %s",
                    (str(reply.get("id") or "") or None, status, template_id))
    conn.commit()
    return {"id": str(template_id), "status": status, "meta_id": reply.get("id"), "library_template_name": item["name"]}
