from app.tools.base import Tool


class SaveFact(Tool):
    name = "save_fact"
    description = "Remember a durable fact about the user (preference, person, date). Overwrites the same key."
    parameters = {"type": "object", "properties": {
        "key": {"type": "string", "description": "short_snake_case, e.g. favourite_food"},
        "value": {"type": "string"}}, "required": ["key", "value"]}
    risk = "low"

    async def run(self, ctx, key, value):
        k = ctx.services.memory.save_fact(ctx, key, value, source="user")
        return f"Remembered {k}: {value}"

    def notice(self, args):
        return f"Remembered: {args.get('key')} = {args.get('value')}"


class ForgetFact(Tool):
    name = "forget_fact"
    description = "Forget facts and memories matching some text (use 'everything' to wipe all memory)."
    parameters = {"type": "object", "properties": {"what": {"type": "string"}}, "required": ["what"]}
    risk = "low"

    async def run(self, ctx, what):
        n = ctx.services.memory.forget(ctx, what)
        return f"Forgot {n} item(s) matching {what!r}."

    def notice(self, args):
        return f"Forgot: {args.get('what')}"
