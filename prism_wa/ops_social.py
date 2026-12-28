"""Routes for Instagram and Messenger channels (social.py).

    social   status  connect_start  connect_finish  connect_status  connect_choose  disconnect
"""
from __future__ import annotations

import os

from prism_wa import social, social_comments, social_ice_breakers, social_menu
from prism_wa.ops_common import jsonable, managers_only, need


def _app_id() -> str:
    return (os.environ.get("META_APP_ID") or os.environ.get("WA_APP_ID") or "").strip()


def status(cur, t, d):
    return {"accounts": jsonable(social.accounts(cur, t)), "configured": social.GRAPH is not None and social.VAULT is not None, "app_ready": bool(_app_id()),
            "human_agent": social.human_agent_enabled()}


def connect_start(cur, t, d):
    need(d, "redirect_uri")
    managers_only(cur, t, d, "connect Instagram or Messenger")
    return social.start(cur, t, app_id=_app_id(), redirect_uri=d["redirect_uri"])


def connect_finish(cur, t, d):
    need(d, "state", "code")
    return social.finish(cur, t, state=d["state"], code=d["code"], app_id=_app_id(), app_secret=os.environ.get("META_APP_SECRET") or "")


def connect_status(cur, t, d):
    need(d, "state")
    return social.status(cur, t, d["state"])


def connect_choose(cur, t, d):
    need(d, "state", "page_id")
    managers_only(cur, t, d, "connect Instagram or Messenger")
    return {"accounts": jsonable(social.choose(cur, t, state=d["state"], page_id=str(d["page_id"]), messenger=d.get("messenger") is not False,
                                               instagram=d.get("instagram") is not False))}


def disconnect(cur, t, d):
    need(d, "account_id")
    managers_only(cur, t, d, "disconnect Instagram or Messenger")
    social.disconnect(cur, t, d["account_id"])
    return {}


def comment_rules_list(cur, t, d):
    return {"rules": jsonable(social_comments.list_rules(cur, t))}


def comment_rules_save(cur, t, d):
    need(d, "rule")
    managers_only(cur, t, d, "set up comment replies")
    return {"rule": jsonable(social_comments.save_rule(cur, t, d["rule"], d.get("rule_id") or None))}


def comment_rules_delete(cur, t, d):
    need(d, "rule_id")
    managers_only(cur, t, d, "delete comment rules")
    social_comments.delete_rule(cur, t, d["rule_id"])
    return {}


def comment_rules_set_enabled(cur, t, d):
    need(d, "rule_id")
    managers_only(cur, t, d, "switch comment rules on or off")
    social_comments.set_enabled(cur, t, d["rule_id"], d.get("enabled") is True)
    return {}


def comment_rules_test(cur, t, d):
    """Would this rule answer this comment? (The rule is checked first, so a typo is told in words.)"""
    need(d, "rule", "text")
    rule = social_comments.check_rule(d["rule"])
    return {"matches": social_comments.matches(rule, str(d["text"]))}


def comment_log(cur, t, d):
    return {"log": jsonable(social_comments.log_rows(cur, t, int(d.get("limit") or 50)))}


def ice_get(cur, t, d):
    need(d, "account_id")
    return jsonable(social_ice_breakers.get(cur, t, d["account_id"]))


def ice_save(cur, t, d):
    need(d, "account_id")
    managers_only(cur, t, d, "change the ice breakers")
    return jsonable(social_ice_breakers.save(cur, t, d["account_id"], d.get("items") or []))


def ice_clear(cur, t, d):
    need(d, "account_id")
    managers_only(cur, t, d, "remove the ice breakers")
    return jsonable(social_ice_breakers.clear(cur, t, d["account_id"]))


def menu_get(cur, t, d):
    need(d, "account_id")
    return jsonable(social_menu.get(cur, t, d["account_id"]))


def menu_save(cur, t, d):
    need(d, "account_id")
    managers_only(cur, t, d, "change the menu")
    return jsonable(social_menu.save(cur, t, d["account_id"], d.get("items") or []))


def menu_clear(cur, t, d):
    need(d, "account_id")
    managers_only(cur, t, d, "remove the menu")
    return jsonable(social_menu.clear(cur, t, d["account_id"]))


OPS = {"/internal/social/menu/get": menu_get, "/internal/social/menu/save": menu_save, "/internal/social/menu/clear": menu_clear, "/internal/social/ice_breakers/get": ice_get, "/internal/social/ice_breakers/save": ice_save, "/internal/social/ice_breakers/clear": ice_clear, "/internal/social/comments/rules": comment_rules_list, "/internal/social/comments/save": comment_rules_save, "/internal/social/comments/delete": comment_rules_delete,
       "/internal/social/comments/set_enabled": comment_rules_set_enabled, "/internal/social/comments/test": comment_rules_test, "/internal/social/comments/log": comment_log,
       "/internal/social/status": status, "/internal/social/connect_start": connect_start, "/internal/social/connect_finish": connect_finish,
       "/internal/social/connect_status": connect_status, "/internal/social/connect_choose": connect_choose, "/internal/social/disconnect": disconnect}
