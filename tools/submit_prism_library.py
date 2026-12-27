"""Submit Prism's own template library to ONE WhatsApp Business Account and report what Meta decides (28-Nov-2026).

    python tools/submit_prism_library.py submit WABA_ID     # submits what is not yet submitted, stops before Meta's hourly cap
    python tools/submit_prism_library.py leftovers WABA_ID   # the skipped ones: uploads a sample picture / PDF / video, then submits
    python tools/submit_prism_library.py check  WABA_ID     # reads every template's status from Meta and writes the report

Why: the owner wants all of Prism's library proven approvable before customers get it automatically. Each template is
submitted under the name `pl_<key>` so it never clashes with the account's own templates.

Progress lives in ~/prism-test-logs/prism_library_submit.json, so `submit` can be run again after an hour and carries on
where it stopped. `check` writes ~/prism-test-logs/prism_library_report.csv (name, category asked, category Meta gave,
status, Meta's reason). Templates that need a sample file (picture / video / document header) or an Android app are
skipped and listed. Asks for a system-user token (hidden; paste with right-click) unless PRISM_META_TOKEN is set; the
token is never printed or saved. Touches no database.
"""
from __future__ import annotations

import csv
import getpass
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from prism_wa import template_library as L, templates as T   # noqa: E402
from prism_wa.graph import Graph, GraphError                  # noqa: E402

LOGS = os.path.join(os.path.expanduser("~"), "prism-test-logs")
STATE = os.path.join(LOGS, "prism_library_submit.json")
REPORT = os.path.join(LOGS, "prism_library_report.csv")
PREFIX = "pl_"
PER_RUN = 95                      # Meta allows 100 new templates an hour per account; keep a margin


def token() -> str:
    raw = os.environ.get("PRISM_META_TOKEN") or getpass.getpass("System-user token (hidden; paste with RIGHT-CLICK): ")
    tok = "".join(ch for ch in raw if ch.isprintable() and not ch.isspace())
    if not tok.startswith("EAA") or len(tok) < 100:
        sys.exit("That does not look like a Meta access token (%d characters). Paste it with right-click." % len(tok))
    return tok


def load() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save(state: dict) -> None:
    os.makedirs(LOGS, exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)


def skip_reason(t: dict) -> str:
    if t.get("needs_media"):
        return "needs a sample %s for its header" % t["needs_media"]
    if t.get("needs_app"):
        return "needs an Android app package and hash"
    return ""


def submit(graph: Graph, tok: str, waba: str) -> None:
    state = load()
    sent = 0
    for t in L.LIBRARY:
        name = PREFIX + t["key"]
        if name in state and state[name].get("status") not in ("ERROR",):
            continue
        why = skip_reason(t)
        if why:
            state[name] = {"status": "SKIPPED", "reason": why, "category": t["category"], "industry": t.get("industry")}
            continue
        problems = T.errors(T.lint(name=name, language=t["language"], category=t["category"], components=t["components"]))
        if problems:
            state[name] = {"status": "LINT", "reason": "; ".join(p.message for p in problems), "category": t["category"],
                           "industry": t.get("industry")}
            continue
        if sent >= PER_RUN:
            print("Stopped at %d this run (Meta's hourly cap). Run `submit` again in an hour to carry on." % sent)
            break
        try:
            reply = graph.create_template(tok, waba, {"name": name, "language": t["language"], "category": t["category"],
                                                      "components": t["components"]})
            state[name] = {"status": str(reply.get("status") or "PENDING").upper(), "id": reply.get("id"), "category": t["category"],
                           "meta_category": reply.get("category"), "industry": t.get("industry")}
        except GraphError as e:
            state[name] = {"status": "ERROR", "reason": str(e), "category": t["category"], "industry": t.get("industry")}
            if "limit" in str(e).lower() or "rate" in str(e).lower():
                print("Meta says a limit was reached:", e)
                save(state)
                break
        sent += 1
        print("%3d  %-45s %s" % (sent, name, state[name]["status"]))
        save(state)
        time.sleep(0.5)
    save(state)
    summary(state)


APP_ID = os.environ.get("WA_APP_ID") or "1588055710027509"
MIME = {"IMAGE": ("sample.png", "image/png"), "DOCUMENT": ("sample.pdf", "application/pdf"), "VIDEO": ("sample.mp4", "video/mp4")}


def _png(w: int = 800, h: int = 418) -> bytes:
    """A plain coloured PNG, made with the standard library (Meta only needs to see a picture)."""
    import struct
    import zlib
    row = b"\x00" + bytes((37, 99, 235)) * w
    raw = zlib.compress(row * h, 9)
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)  # noqa: E731
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def _pdf() -> bytes:
    """A one-page PDF that says 'Sample'."""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            None, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    stream = b"BT /F1 36 Tf 200 420 Td (Sample) Tj ET"
    objs[3] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)


def _video() -> bytes:
    path = os.environ.get("PRISM_SAMPLE_MP4") or input("Path to any short .mp4 (under 16 MB) for the video template, or Enter to skip it: ").strip().strip('"')
    if not path:
        return b""
    with open(path, "rb") as f:
        return f.read()


def _fill_headers(graph: Graph, tok: str, comps: list, handles: dict) -> list:
    """Copy of the components with a Meta upload handle as the example of every media header (cards included)."""
    import copy
    comps = copy.deepcopy(comps)

    def fill(c):
        fmt = c.get("format")
        if c.get("type") == "HEADER" and fmt in MIME:
            if fmt not in handles:
                data = {"IMAGE": _png, "DOCUMENT": _pdf, "VIDEO": _video}[fmt]()
                if not data:
                    raise ValueError("no %s sample" % fmt.lower())
                handles[fmt] = graph.resumable_upload(tok, APP_ID, MIME[fmt][0], MIME[fmt][1], data)
            c["example"] = {"header_handle": [handles[fmt]]}
    for c in comps:
        fill(c)
        for card in c.get("cards") or []:
            for cc in card.get("components") or []:
                fill(cc)
    return comps


def leftovers(graph: Graph, tok: str, waba: str) -> None:
    """The templates `submit` skipped: media headers get a sample file uploaded to Meta; a location header and the OTP
    templates (with a sample Android app) go as they are."""
    state, handles = load(), {}
    for t in L.LIBRARY:
        name = PREFIX + t["key"]
        if not skip_reason(t) or state.get(name, {}).get("status") in ("APPROVED", "PENDING"):
            continue
        try:
            comps = _fill_headers(graph, tok, t["components"], handles)
        except (ValueError, GraphError) as e:
            state[name] = {"status": "SKIPPED", "reason": "sample not uploaded: %s" % e, "category": t["category"], "industry": t.get("industry")}
            print("     %-45s skipped (%s)" % (name, e))
            continue
        problems = T.errors(T.lint(name=name, language=t["language"], category=t["category"], components=comps))
        if problems:
            state[name] = {"status": "LINT", "reason": "; ".join(p.message for p in problems), "category": t["category"], "industry": t.get("industry")}
            print("     %-45s LINT: %s" % (name, state[name]["reason"]))
            continue
        try:
            reply = graph.create_template(tok, waba, {"name": name, "language": t["language"], "category": t["category"], "components": comps})
            state[name] = {"status": str(reply.get("status") or "PENDING").upper(), "id": reply.get("id"), "category": t["category"],
                           "meta_category": reply.get("category"), "industry": t.get("industry")}
        except GraphError as e:
            state[name] = {"status": "ERROR", "reason": "%s %s" % (e, getattr(e, "details", "") or ""), "category": t["category"], "industry": t.get("industry")}
        print("     %-45s %s" % (name, state[name]["status"]))
        save(state)
    save(state)
    summary(state)


def check(graph: Graph, tok: str, waba: str) -> None:
    state = load()
    after, seen = "", {}
    while True:
        page = graph.list_templates(tok, waba, after=after)
        for item in page.get("data") or []:
            if str(item.get("name") or "").startswith(PREFIX):
                seen[item["name"]] = item
        paging = page.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after") if paging.get("next") else ""
        if not after:
            break
    for name, item in seen.items():
        row = state.setdefault(name, {})
        row.update(status=str(item.get("status") or "").upper(), meta_category=item.get("category"),
                   reason=item.get("rejected_reason") if item.get("rejected_reason") not in (None, "NONE") else row.get("reason", ""))
    save(state)
    with open(REPORT, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "industry", "category_asked", "category_meta", "status", "reason"])
        for name in sorted(state):
            r = state[name]
            w.writerow([name, r.get("industry", ""), r.get("category", ""), r.get("meta_category") or "", r.get("status", ""), r.get("reason") or ""])
    summary(state)
    print("Report:", REPORT)


def summary(state: dict) -> None:
    counts = {}
    for r in state.values():
        counts[r.get("status", "?")] = counts.get(r.get("status", "?"), 0) + 1
    moved = sum(1 for r in state.values() if r.get("meta_category") and r.get("meta_category") != r.get("category"))
    print("\nOf %d in the library: %s%s" % (len(L.LIBRARY), ", ".join("%s %d" % kv for kv in sorted(counts.items())),
                                          (" | Meta changed the category of %d" % moved) if moved else ""))


def main() -> int:
    if len(sys.argv) < 3 or sys.argv[1] not in ("submit", "check", "leftovers"):
        print(__doc__)
        return 1
    waba = sys.argv[2]
    graph, tok = Graph(), token()
    {"submit": submit, "check": check, "leftovers": leftovers}[sys.argv[1]](graph, tok, waba)
    return 0


if __name__ == "__main__":
    sys.exit(main())
