"""Live check of Meta's Template Library on one WhatsApp Business Account (28-Nov-2026).

    python tools/try_meta_library.py WABA_ID

1. Asks for a system-user token (hidden; never printed or saved).
2. Lists Meta's library (English) through meta_library.browse: what the app would show.
3. Asks which one to submit and under what name; for a button, asks for the website / phone. Nothing is sent
   until you type its number. Submitting creates ONE real template on the account (it can be deleted in WhatsApp Manager).
Prints Meta's answer (id, status). Uses prism_wa.graph / meta_library only; touches no database.
"""
from __future__ import annotations

import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from prism_wa import meta_library as ML                       # noqa: E402
from prism_wa.graph import Graph, GraphError                   # noqa: E402

WABA = sys.argv[1] if len(sys.argv) > 1 else ""


def main() -> int:
    if not WABA:
        print(__doc__)
        return 1
    token = os.environ.get("PRISM_META_TOKEN") or getpass.getpass("System-user token (hidden; paste with RIGHT-CLICK, not Ctrl+V): ")
    token = "".join(ch for ch in token if ch.isprintable() and not ch.isspace())    # Ctrl+V in a hidden prompt leaves \x16
    if not token:
        print("No token, nothing done.")
        return 1
    if not token.startswith("EAA") or len(token) < 100:
        print("That does not look like a Meta access token (%d characters; a real one starts with EAA and is 150+ long)."
              " Paste it with right-click and try again." % len(token))
        return 1
    graph = Graph()
    try:
        page = ML.browse(graph, token, language="en_US")
    except GraphError as e:
        print("Meta refused the library read:", e)
        return 2
    items = page["library"]
    print("\nMeta's library: %d templates on the first page%s\n" % (len(items), " (more pages exist)" if page["after"] else ""))
    for n, it in enumerate(items, 1):
        needs = ", ".join("%s button" % b["type"].lower().replace("_", " ") for b in it["button_inputs"]) or "nothing"
        print("%3d. %-40s %-18s needs: %s" % (n, it["name"], it["topic"], needs))
    pick = input("\nNumber to submit (Enter = stop, nothing sent): ").strip()
    if not pick:
        print("Stopped. Only the list was read.")
        return 0
    item = items[int(pick) - 1]
    body = next(c["text"] for c in item["components"] if c["type"] == "BODY")
    print("\nWords (fixed by Meta):\n  " + body)
    name = input("Name for your copy [%s]: " % item["name"].rsplit("_", 1)[0]).strip() or item["name"].rsplit("_", 1)[0]
    inputs = []
    for b in item["button_inputs"]:
        if b["type"] == "URL":
            url = input('Website for the "%s" button: ' % b["text"]).strip()
            ex = input("  One full example address (only if it has {{1}}): ").strip() if "{{" in url else ""
            inputs.append({"index": b["index"], "url": url, "example": ex})
        else:
            inputs.append({"index": b["index"], "phone_number": input('Phone for the "%s" button (+91...): ' % b["text"]).strip()})
    try:
        button_inputs = ML.check_inputs(item, inputs)
    except Exception as e:
        print("Not sent:", e)
        return 3
    payload = {"name": name, "language": item["language"], "category": "UTILITY", "library_template_name": item["name"]}
    if button_inputs:
        payload["library_template_button_inputs"] = button_inputs
    if input("\nSubmit '%s' to account %s now? Type yes: " % (name, WABA)).strip().lower() != "yes":
        print("Not sent.")
        return 0
    try:
        reply = graph.create_template(token, WABA, payload)
    except GraphError as e:
        print("Meta refused it:", e)
        return 4
    print("\nMeta's answer: id=%s status=%s category=%s" % (reply.get("id"), reply.get("status"), reply.get("category")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
