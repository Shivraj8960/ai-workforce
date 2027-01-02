"""Apps offered in the connect form, with the access that is asked for when signing in.

Addresses and scopes follow the official pages of each provider. An app that is not listed
here works the same way; the customer then types its address.
"""

from . import app_sign_in


_GOOGLE = "https://accounts.google.com"
_SCOPE = "https://www.googleapis.com/auth/"


def _google(name, label, host, *scopes):
    return {"name": name, "label": label, "url": f"https://{host}.googleapis.com/mcp/v1", "issuer": _GOOGLE,
            "scopes": tuple(_SCOPE + scope for scope in scopes)}


# https://developers.google.com/workspace/guides/configure-mcp-servers
# https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md
APPS = (
    _google("gmail", "Gmail", "gmailmcp", "gmail.readonly", "gmail.compose", "gmail.modify"),
    _google("calendar", "Google Calendar", "calendarmcp", "calendar.calendarlist.readonly",
            "calendar.events.freebusy", "calendar.events.readonly", "calendar.events"),
    _google("sheets", "Google Sheets", "sheetsmcp", "drive.readonly", "drive.file",
            "spreadsheets.readonly", "spreadsheets"),
    _google("drive", "Google Drive", "drivemcp", "drive.readonly", "drive.file"),
    _google("docs", "Google Docs", "docsmcp", "drive.readonly", "drive.file", "documents.readonly", "documents"),
    {"name": "github", "label": "GitHub", "url": "https://api.githubcopilot.com/mcp/",
     "issuer": "https://github.com/login/oauth", "scopes": ()},
    # https://developers.hubspot.com/docs/apps/developer-platform/build-apps/create-a-custom-mcp-connector
    # The person who signs in chooses the access there. HubSpot does not accept scopes from here.
    {"name": "hubspot", "label": "HubSpot CRM", "url": "https://mcp.hubspot.com/",
     "issuer": "https://mcp.hubspot.com", "scopes": ()},
    # Not an MCP server, see whatsapp.py. The two numbers complete the address.
    {"name": "whatsapp", "label": "WhatsApp Business", "url": "https://graph.facebook.com/", "issuer": None,
     "scopes": (), "parts": ("Messaging account ID", "Phone number ID")},
)


def offered():
    """What the form shows. `sign_in` tells whether the operator prepared browser sign-in."""
    clients = app_sign_in.registered_clients()
    return [{"name": app["name"], "label": app["label"], "url": app["url"], "sign_in": app["issuer"] in clients,
             "parts": app.get("parts", ())}
            for app in APPS]


def usual_scopes(url):
    """The access a listed app needs. Providers often publish everything they have instead."""
    return next((list(app["scopes"]) for app in APPS if app["url"] == url), [])


def issuer(url):
    """The sign-in server of a listed app. None for every other address."""
    return next((app["issuer"] for app in APPS if app["url"] == url), None)
