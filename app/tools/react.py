from app.tools.base import Tool


class ReactToMessage(Tool):
    name = "react_to_message"
    description = ("React to the user's latest message with one emoji for a FEELING, like a friend on WhatsApp: "
                   "😂 ❤️ 🙏 🎉 😢 😮 when the message really carries it. Rarely. (👀 / 👍 for searching or doing "
                   "things are added automatically.) Set whole_reply=true when the reaction IS your answer "
                   "('ok thanks', 'gn') and you'll send no text.")
    parameters = {"type": "object", "properties": {
        "emoji": {"type": "string", "description": "One emoji, e.g. 😂 ❤️ 👍 🙏 🎉 😮 😢"},
        "whole_reply": {"type": "boolean", "description": "True if this reaction replaces a text reply."}},
        "required": ["emoji"]}
    risk = "read"

    async def run(self, ctx, emoji, whole_reply=False):
        emoji = (emoji or "").strip()
        if not emoji or len(emoji) > 8 or any(ch.isalnum() for ch in emoji):
            return "Error: give exactly one emoji."
        if not ctx.services.channels.get(ctx.extra.get("channel")) or not ctx.extra.get("message_id"):
            return "Error: there's no message to react to here."
        if ctx.extra.get("reacted"):
            return f"Not sent: this message already has a {ctx.extra['reacted']} reaction. Just reply."
        if not whole_reply and not reaction_budget_ok(ctx.db, ctx.services.settings.reaction_every):
            return "Not sent: you reacted very recently, and reacting every time gets annoying. Just reply in words."
        await send_reaction(ctx, emoji)
        return f"Reacted {emoji}."


async def send_reaction(ctx, emoji: str) -> bool:
    """React to the message this task is answering, at most once, and remember it."""
    channel = ctx.services.channels.get(ctx.extra.get("channel"))
    message_id = ctx.extra.get("message_id")
    if not channel or not message_id or ctx.extra.get("reacted"):
        return False
    ctx.extra["reacted"] = emoji
    await channel.send_reaction(ctx.phone, message_id, emoji)
    ctx.db.execute("UPDATE messages SET reaction = ? WHERE role = 'user' AND channel_message_id = ?",
                   (emoji, message_id))
    return True


# Reactions that come from what the agent actually does, like a person going "👀 looking…" or "👍 on it".
LOOKING = {"web_search", "web_fetch", "browser_open", "browser_read", "flight_status", "gmail_search", "gmail_read",
           "drive_search", "drive_read", "calendar_list", "tasks_list", "read_my_file"}
QUIET = {"react_to_message", "save_fact", "forget_fact", "list_my_files", "list_reminders", "search_notes",
         "browser_back", "browser_close", "browser_press", "browser_screenshot", "browser_show_user", "ask_for_code"}


def work_reaction(tool, risk: str) -> str | None:
    """👀 for searching / looking something up, 👍 for doing something, nothing for bookkeeping."""
    if tool.name in QUIET:
        return None
    if tool.name in LOOKING or (risk == "read" and tool.external):
        return "👀"
    if risk in ("low", "high"):
        return "👍"
    return None


def reaction_budget_ok(db, every: int) -> bool:
    """At most one reaction per `every` user messages, so it stays special."""
    if every <= 1:
        return True
    last = db.one("SELECT MAX(id) FROM messages WHERE role = 'user' AND reaction IS NOT NULL")[0]
    if last is None:
        return True
    since = db.one("SELECT COUNT(*) FROM messages WHERE role = 'user' AND id >= ?", (last,))[0]
    return since > every
