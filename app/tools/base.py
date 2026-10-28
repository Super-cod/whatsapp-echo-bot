"""Base class for tools. Subclass it in any file under app/tools/ and it is picked up automatically.

    class Hello(Tool):
        name = "hello"
        description = "Say hello to someone."
        parameters = {"type": "object", "properties": {"who": {"type": "string"}}, "required": ["who"]}
        risk = "read"            # read | low | high
        async def run(self, ctx, who):
            return f"Hello {who}!"
"""
import json
from pathlib import Path

from app.config import Settings
from app.customers.store import CustomerContext

RISKS = ("read", "low", "high")


class Tool:
    name: str = ""
    description: str = ""
    parameters: dict = {"type": "object", "properties": {}}
    risk: str = "read"
    timeout: float = 60
    external: bool = False  # True if the output is outside content (web, email, files)

    def available(self, settings: Settings) -> bool:
        """Return False to hide the tool from the model (e.g. missing credentials)."""
        return True

    def allowed_for(self, ctx: CustomerContext) -> bool:
        """Return False to hide the tool from a particular customer (e.g. owner-only tools)."""
        return True

    async def risk_for(self, ctx: CustomerContext, args: dict) -> str:
        """Risk for this specific call. Override when it depends on the arguments."""
        return self.risk

    def preview(self, args: dict) -> str:
        """Plain description of exactly what will happen, shown when asking for approval."""
        return f"{self.name}: {json.dumps(args, ensure_ascii=False)}"

    def notice(self, args: dict) -> str | None:
        """Short note appended to the reply after a low-risk action."""
        return f"Did: {self.name}"

    async def approval_attachment(self, ctx: CustomerContext, args: dict) -> Path | None:
        """Optional image (e.g. a screenshot) sent along with the approval request."""
        return None

    async def run(self, ctx: CustomerContext, **kwargs):
        raise NotImplementedError

    def schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}
