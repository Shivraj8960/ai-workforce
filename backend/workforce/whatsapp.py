"""WhatsApp Business as a connected app, over Meta's official Cloud API.

Meta's own MCP server only accepts a fixed list of clients, so this module offers a few tools
in the same form as an MCP server does. Permissions and approvals therefore work the same way.
A template message carries its complete text. What the customer approves is compared with the
template again right before sending, so an edited template can never go out under an old approval.
"""

import json
import re
from urllib.parse import urlencode, urlsplit

from . import outbound
from .mcp_client import AppError, Refused, SignInNeeded, one_line


HOST = "graph.facebook.com"
VERSION = "v27.0"
PAGES, PER_PAGE = 20, 100
LISTED_CHARS = 60_000
# Meta answers with a code; the HTTP status alone does not tell what happened.
_SIGN_IN = {0, 104, 190}
_BUSY = {4, 80007, 130429, 131048, 131056}
_VARIABLE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_RECIPIENT = {"type": "string", "description": "Phone number with plus sign and country code, such as +14155550123"}

TOOLS = [
    {"name": "number_status", "title": "Check the WhatsApp number",
     "description": "Shows the business name, the quality rating and whether this number can send messages.",
     "schema": {"type": "object", "properties": {}, "additionalProperties": False}, "reads_only": True},
    {"name": "list_templates", "title": "Read the message templates",
     "description": "Lists approved message templates with their text and variables.",
     "schema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Only templates whose name contains this"}},
         "additionalProperties": False}, "reads_only": True},
    {"name": "send_template", "title": "Send a template message",
     "description": "Sends one approved template to one person who agreed to get messages from this business. Meta may "
                    "charge for it. Read list_templates first.",
     "schema": {"type": "object", "properties": {
         "to": _RECIPIENT,
         "template": {"type": "string", "description": "Exact template name"},
         "language": {"type": "string", "description": "Exact language code of the template, such as en_US"},
         "header_value": {"type": "string", "description": "Value of the variable in the header, if it has one"},
         "values": {"type": "object", "description": "One text for each variable of the body, such as {\"1\": \"Ada\"}"},
         "text": {"type": "string", "description": "The complete message with all values filled in. "
                                                   "It must match the template, because the customer approves this text"}},
         "required": ["to", "template", "language", "text"], "additionalProperties": False}, "reads_only": False},
    {"name": "send_text", "title": "Answer with a text message",
     "description": "Sends free text to one person. WhatsApp delivers it only within 24 hours after that person "
                    "last wrote to this number. Otherwise use send_template.",
     "schema": {"type": "object", "properties": {
         "to": _RECIPIENT, "text": {"type": "string", "description": "At most 4096 characters"}},
         "required": ["to", "text"], "additionalProperties": False}, "reads_only": False},
]


def handles(url):
    return urlsplit(url).hostname == HOST


def _ids(url):
    """An address names the messaging account and the phone number: https://graph.facebook.com/ACCOUNT/NUMBER"""
    found = re.fullmatch(r"https://graph\.facebook\.com/([0-9]{5,30})/([0-9]{5,30})/?", url)
    if not found:
        raise Refused("Enter the messaging account ID and the phone number ID from the WhatsApp API setup page of Meta.")
    return found[1], found[2]


def _request(target, path, query=None, body=None):
    if not target.token:
        raise Refused("WhatsApp needs an access token of a system user.")
    url = f"https://{HOST}/{VERSION}/{path}" + ("?" + urlencode(query) if query else "")
    headers = {"Authorization": "Bearer " + target.token, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body, ensure_ascii=False).encode()
    try:
        reply = outbound.request("GET" if body is None else "POST", url, headers=headers, body=body, timeout=30)
    except outbound.OutboundError as exc:
        raise AppError(str(exc), reached=exc.reached) from None
    answer = reply.json()
    if reply.status >= 500:
        raise AppError("WhatsApp had an internal error.", reached=True)
    error = answer.get("error") if answer else None
    if isinstance(error, dict) or reply.status >= 300:
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        if reply.status == 401 or code in _SIGN_IN:
            raise SignInNeeded("WhatsApp did not accept the access token.")
        if code in _BUSY or reply.status == 429:
            raise Refused("WhatsApp is receiving too many messages from this account. Try again later.")
        data = error.get("error_data") if isinstance(error.get("error_data"), dict) else {}
        reason = one_line(data.get("details") or error.get("message"), 400) or f"HTTP {reply.status}"
        raise Refused("WhatsApp refused this: " + reason)
    if answer is None:
        raise AppError("WhatsApp sent an answer that could not be understood.", reached=True)
    return answer


def _pages(target, path, query):
    """Every entry of a list. The address of the next page is built here, not taken from the answer."""
    query, seen = {**query, "limit": PER_PAGE}, set()
    for _ in range(PAGES):
        answer = _request(target, path, query)
        data = answer.get("data")
        yield from (item for item in data if isinstance(item, dict)) if isinstance(data, list) else ()
        paging = answer.get("paging") if isinstance(answer.get("paging"), dict) else {}
        cursors = paging.get("cursors") if isinstance(paging.get("cursors"), dict) else {}
        after = cursors.get("after")
        if not paging.get("next") or not isinstance(after, str) or after in seen or len(after) > 4000:
            return
        seen.add(after)
        query["after"] = after


def list_tools(target):
    """Prove that the token reaches this account and that the number belongs to it."""
    account, number = _ids(target.url)
    if not any(item.get("id") == number for item in _pages(target, account + "/phone_numbers", {"fields": "id"})):
        raise Refused("This phone number ID does not belong to this messaging account.")
    return None, [dict(tool) for tool in TOOLS]


def _template(item):
    """What a template says and needs, or why it cannot be sent from here."""
    parts, buttons, problem = {}, [], None
    components = item.get("components") if isinstance(item.get("components"), list) else []
    for part in components:
        part = part if isinstance(part, dict) else {}
        kind, text = str(part.get("type")).upper(), part.get("text")
        if kind == "BUTTONS":
            for button in part.get("buttons") if isinstance(part.get("buttons"), list) else []:
                button = button if isinstance(button, dict) else {}
                buttons.append(one_line(button.get("text"), 100))
                if (button.get("type") not in ("QUICK_REPLY", "URL", "PHONE_NUMBER")
                        or _VARIABLE.search(str(button.get("url", "")))):
                    problem = "its buttons need more than text"
        elif kind in ("HEADER", "BODY", "FOOTER") and isinstance(text, str) and (
                kind != "HEADER" or str(part.get("format", "TEXT")).upper() == "TEXT"):
            parts[kind] = text
        else:
            problem = "it contains more than text"
    if str(item.get("category")).upper() == "AUTHENTICATION":
        problem = "it is meant for sign-in codes"
    if "BODY" not in parts:
        problem = problem or "it has no text"
    variables = {kind: list(dict.fromkeys(_VARIABLE.findall(text))) for kind, text in parts.items()}
    return {"parts": parts, "buttons": buttons, "problem": problem, "header": variables.get("HEADER", []),
            "body": variables.get("BODY", []), "named": str(item.get("parameter_format")).upper() == "NAMED"}


def _templates(target, **query):
    account, _number = _ids(target.url)
    return _pages(target, account + "/message_templates", {
        "fields": "name,language,status,category,parameter_format,components", **query})


def _listing(target, wanted):
    shown, size, left = [], 0, 0
    for item in _templates(target, status="APPROVED"):
        if item.get("status") != "APPROVED" or wanted.lower() not in str(item.get("name")).lower():
            continue
        found = _template(item)
        entry = {"template": item.get("name"), "language": item.get("language"), "category": item.get("category")}
        if found["problem"]:
            entry["cannot_be_sent_here"] = found["problem"]
        else:
            entry["text"] = "\n\n".join(found["parts"][kind] for kind in ("HEADER", "BODY", "FOOTER")
                                        if kind in found["parts"])
            entry.update({key: value for key, value in (
                ("variables", found["body"]), ("header_variable", found["header"]), ("buttons", found["buttons"])) if value})
        line = json.dumps(entry, ensure_ascii=False)
        size += len(line)
        if size > LISTED_CHARS:
            left += 1
        else:
            shown.append(line)
    if left:
        shown.append(f"{left} more templates. Search by name to see them.")
    return "\n".join(shown) or "There is no approved template" + (" with this name." if wanted else ".")


def _recipient(arguments):
    to = arguments["to"]
    # Without the plus sign, WhatsApp adds the country code of the business and may reach a stranger.
    if not re.fullmatch(r"\+[1-9][0-9]{6,14}", to):
        raise Refused("Write the phone number with plus sign and country code and without spaces, such as +14155550123.")
    return to


def _filled(target, arguments):
    """The template part of a message, after checking that it says exactly the given text."""
    name, language = arguments["template"], arguments["language"]
    item = next((item for item in _templates(target, name=name)
                 if item.get("name") == name and item.get("language") == language), None)
    if not item or item.get("status") != "APPROVED":
        raise Refused("There is no approved template with this name and language.")
    found = _template(item)
    if found["problem"]:
        raise Refused(f"This template cannot be sent from here, because {found['problem']}.")
    values, header = arguments.get("values") or {}, arguments.get("header_value")
    if set(values) != set(found["body"]):
        raise Refused("This template needs exactly these values: " + (", ".join(found["body"]) or "none") + ".")
    if bool(found["header"]) != (header is not None):
        raise Refused("This template needs a header_value." if found["header"] else "This template has no header_value.")
    given = [*values.values(), *([header] if header is not None else [])]
    if not all(isinstance(value, str) and value.strip() and not re.search(r"[\r\n\t]| {5}", value) for value in given):
        raise Refused("Every value must be one line of text and must not be empty.")
    filled = {"HEADER": dict.fromkeys(found["header"], header), "BODY": values, "FOOTER": {}}
    text = "\n\n".join(_VARIABLE.sub(lambda match, kind=kind: filled[kind].get(match[1], match[0]), found["parts"][kind])
                       for kind in ("HEADER", "BODY", "FOOTER") if kind in found["parts"])
    if text.split() != arguments["text"].split():
        raise Refused("The text does not match the template. With these values it says: " + json.dumps(
            text, ensure_ascii=False)[:5000])
    components = []
    for kind, names in (("header", found["header"]), ("body", found["body"])):
        if names:
            # Numbered values are sent by position, in the order of their numbers.
            ordered = names if found["named"] else sorted(names, key=lambda key: int(key) if key.isdigit() else 0)
            components.append({"type": kind, "parameters": [
                {"type": "text", **({"parameter_name": key} if found["named"] else {}), "text": filled[kind.upper()][key]}
                for key in ordered]})
    return {"name": name, "language": {"code": language}, **({"components": components} if components else {})}


def _message(target, tool, arguments):
    account, _number = _ids(target.url)
    message = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": _recipient(arguments),
               "messaging_account_id": account}
    if tool == "send_template":
        return {**message, "type": "template", "template": _filled(target, arguments)}
    if not arguments["text"].strip() or len(arguments["text"]) > 4096:
        raise Refused("The text must have between 1 and 4096 characters.")
    return {**message, "type": "text", "text": {"body": arguments["text"], "preview_url": False}}


def check(target, tool, arguments):
    """Find mistakes while the employee can still correct them. Nothing is sent."""
    _message(target, tool["name"], arguments)


def call_tool(target, tool, arguments):
    """Run one tool once and return (worked, text). A message is never sent a second time."""
    name = tool["name"]
    _account, number = _ids(target.url)
    if name == "list_templates":
        return True, _listing(target, arguments.get("name", ""))
    if name == "number_status":
        found = _request(target, number, {
            "fields": "display_phone_number,verified_name,quality_rating,health_status"})
        health = found.get("health_status") if isinstance(found.get("health_status"), dict) else {}
        return True, json.dumps({
            "number": found.get("display_phone_number"), "business_name": found.get("verified_name"),
            "quality": found.get("quality_rating"), "can_send": health.get("can_send_message")}, ensure_ascii=False)
    if name not in ("send_template", "send_text"):
        raise Refused("WhatsApp has no such tool.")
    try:
        message = _message(target, name, arguments)
    except AppError as exc:
        exc.reached = False  # Only the template was read.
        raise
    answer = _request(target, number + "/messages", body=message)
    sent = answer.get("messages") if isinstance(answer.get("messages"), list) else []
    sent = sent[0] if sent and isinstance(sent[0], dict) else {}
    if not isinstance(sent.get("id"), str):
        raise AppError("WhatsApp did not confirm the message.", reached=True)
    return True, ("WhatsApp accepted the message. That does not prove that it was delivered. "
                  f"Message ID: {one_line(sent['id'], 200)}")
