"""Work reactions on the user's message: 👀 while the agent looks something up, 👍 while it does something.

Feeling reactions (😂 🙏 🎉 …) come from app/core/reaction_picker.py, not from the model.
A message gets at most one reaction: whoever claims messages.reaction first wins.
"""


async def send_reaction(ctx, emoji: str) -> bool:
    """React to the message this task is answering, at most once, and remember it."""
    channel = ctx.services.channels.get(ctx.extra.get("channel"))
    message_id = ctx.extra.get("message_id")
    if not channel or not message_id or ctx.extra.get("reacted"):
        return False
    ctx.extra["reacted"] = emoji
    claimed = ctx.db.execute("UPDATE messages SET reaction = ? WHERE role = 'user' AND channel_message_id = ? "
                             "AND reaction IS NULL", (emoji, message_id)).rowcount
    if not claimed:
        return False  # it already has one (e.g. a feeling reaction)
    await channel.send_reaction(ctx.phone, message_id, emoji)
    return True


# Reactions that come from what the agent actually does, like a person going "👀 looking…" or "👍 on it".
LOOKING = {"web_search", "web_fetch", "browser_open", "browser_read", "flight_status", "gmail_search", "gmail_read",
           "drive_search", "drive_read", "calendar_list", "tasks_list", "read_my_file"}
QUIET = {"save_fact", "forget_fact", "list_my_files", "list_reminders", "search_notes",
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
