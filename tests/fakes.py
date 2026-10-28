"""A scripted LLM for tests. No network, deterministic."""
import itertools

from app.core.llm import LLMClient, LLMResponse, ToolCall

_ids = itertools.count(1)


def text(t: str) -> LLMResponse:
    return LLMResponse(text=t, input_tokens=10, output_tokens=5, cost=0.001, model="fake")


def call(name: str, **args) -> LLMResponse:
    return LLMResponse(text=None, tool_calls=[ToolCall(id=f"call_{next(_ids)}", name=name, arguments=args)],
                       input_tokens=10, output_tokens=5, cost=0.001, model="fake")


class FakeLLM(LLMClient):
    """`script` is either a list of responses (consumed in order) or a function
    (messages, tools) -> LLMResponse."""

    def __init__(self, script=None, delay: float = 0):
        self.configured = True
        self.model_name = "fake"
        self.script = script if script is not None else (lambda m, t: text("ok"))
        self.calls: list[dict] = []
        self.delay = delay

    async def chat(self, messages, tools=None):
        import asyncio
        if self.delay:
            await asyncio.sleep(self.delay)
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        if callable(self.script):
            return self.script(messages, tools)
        if not self.script:
            return text("(script exhausted)")
        return self.script.pop(0)


def echo_llm() -> FakeLLM:
    """Replies 'You said: <last user message>' – handy to check history is passed."""
    def script(messages, tools):
        last = next(m for m in reversed(messages) if m["role"] == "user")
        content = last["content"] if isinstance(last["content"], str) else last["content"][0]["text"]
        return text(f"You said: {content} (history: {sum(1 for m in messages if m['role'] == 'user')})")
    return FakeLLM(script)
