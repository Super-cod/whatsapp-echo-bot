from app.tools.base import Tool


class ReactToMessage(Tool):
    name = "react_to_message"
    description = ("React to the user's latest message with one emoji, like a friend on WhatsApp: 👀 when they ask "
                   "you to search/look something up, 👍 when they ask you to do or check something, 😂 ❤️ 🙏 🎉 😢 😮 "
                   "for jokes, thanks and news. Call it in your first step, alongside your other tool calls.")
    parameters = {"type": "object", "properties": {"emoji": {"type": "string", "description": "One emoji, e.g. 😂 ❤️ 👍 🙏 🎉 😮 😢"}},
                  "required": ["emoji"]}
    risk = "read"

    async def run(self, ctx, emoji):
        emoji = (emoji or "").strip()
        if not emoji or len(emoji) > 8 or any(ch.isalnum() for ch in emoji):
            return "Error: give exactly one emoji."
        channel = ctx.services.channels.get(ctx.extra.get("channel"))
        message_id = ctx.extra.get("message_id")
        if not channel or not message_id:
            return "Error: there's no message to react to here."
        await channel.send_reaction(ctx.phone, message_id, emoji)
        return f"Reacted {emoji}."
