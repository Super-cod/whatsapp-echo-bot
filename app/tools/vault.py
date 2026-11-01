"""The user's vault of saved logins and private details (see app/core/vault.py). The model sees only site
names and labels; values are typed into pages by browser_fill_login / browser_fill_info."""
from app.core.vault import VAULT_MINUTES, listing, make_link
from app.tools.base import Tool


class VaultLink(Tool):
    name = "vault_link"
    description = ("Get a secure one-time link to the user's vault, a private page where THEY type a website login "
                   "(username + password) or a private detail (address, ID number...) to save it encrypted. You never "
                   "see what they type. Use it when a site needs a login that isn't saved, when they want to save, "
                   "change or delete a password or detail, or when they try to send one in chat. Put the link in "
                   "your reply and stop; you're told when they're done.")
    parameters = {"type": "object", "properties": {
        "site": {"type": "string", "description": "Website to pre-fill, e.g. amazon.in (optional)"},
        "reason": {"type": "string", "description": "Shown on the page, e.g. 'Save your Naukri login so I can sign in'"}}}
    risk = "read"

    async def run(self, ctx, site="", reason=""):
        if not ctx.services.crypto:
            return "Error: the vault isn't available (the admin needs to set ENCRYPTION_KEY)."
        link = make_link(ctx.services, ctx.customer_id, reason, site)
        return (f"Send them this link (works for {VAULT_MINUTES} minutes): {link}\n"
                "In one or two short lines: tap it, save the login/detail there (never in this chat), press Done. "
                "Then stop and wait.")


class VaultList(Tool):
    name = "vault_list"
    description = ("List what's saved in the user's vault: websites with a saved login and labels of saved private "
                   "details. Never shows passwords or values.")
    parameters = {"type": "object", "properties": {}}
    risk = "read"

    async def run(self, ctx):
        if not ctx.services.crypto:
            return "The vault isn't available on this assistant."
        v = listing(ctx)
        logins = ", ".join(x["site"] for x in v["logins"]) or "none"
        info = ", ".join(x["label"] for x in v["info"]) or "none"
        return (f"Saved logins: {logins}\nSaved details: {info}\n"
                "Use browser_fill_login / browser_fill_info to type them into a page. vault_link to add or change.")
