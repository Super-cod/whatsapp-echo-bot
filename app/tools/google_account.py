"""Let each user connect (or disconnect) their own Google account from WhatsApp."""
from app.core.google_auth import LINK_MINUTES, SERVICES, connection, disconnect, make_link
from app.tools.base import Tool


class ConnectAccount(Tool):
    name = "connect_account"
    description = ("Get a secure one-time link where the user signs in with Google to give you access to their "
                   "Gmail, Calendar, Tasks (to-dos/notes) or Drive. Use it when they ask for email, calendar, "
                   "to-dos or Drive and you don't have those tools yet, or when a Google tool says to reconnect. "
                   "Put the link in your reply. Never ask for their Google password or log in with the browser.")
    parameters = {"type": "object", "properties": {"services": {
        "type": "array", "items": {"type": "string", "enum": list(SERVICES)},
        "description": "What they want to use; leave empty to offer everything."}}}
    risk = "read"

    def available(self, settings):
        return settings.google_configured

    async def run(self, ctx, services=None):
        if not ctx.services.crypto:
            return "Error: Google sign-in isn't available (the admin needs to set ENCRYPTION_KEY)."
        link = make_link(ctx.services, ctx.customer_id, services)
        have = connection(ctx.services, ctx.customer_id)
        already = (f" Already connected: {have['email']} ({', '.join(have.get('services', []))}); the link lets "
                   "them add more or switch account." if have.get("services") else "")
        return (f"Send them this link (works once, for {LINK_MINUTES} minutes): {link}\n"
                "Tell them to tap it, tick what to share and press Continue with Google; you'll get access "
                f"right after.{already}")


class DisconnectAccount(Tool):
    name = "disconnect_account"
    description = "Disconnect the user's Google account: revoke your access and delete the stored tokens."
    parameters = {"type": "object", "properties": {}}
    risk = "low"

    def available(self, settings):
        return settings.google_configured

    async def run(self, ctx):
        return ("Disconnected: their Google access is revoked and the tokens are deleted."
                if await disconnect(ctx) else "Nothing to disconnect: no Google account was connected.")

    def notice(self, args):
        return "Google disconnected"
