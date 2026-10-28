"""Finds every Tool subclass in app/tools/*.py and registers one instance of each."""
import importlib
import inspect
import logging
import pkgutil

import app.tools as tools_pkg
from app.tools.base import RISKS, Tool

log = logging.getLogger(__name__)

_SKIP = {"base", "registry"}


class ToolRegistry:
    def __init__(self, settings, tools: list[Tool] | None = None):
        self.settings = settings
        self.tools: dict[str, Tool] = {}
        for t in tools if tools is not None else discover():
            self.add(t)

    def add(self, tool: Tool):
        if tool.risk not in RISKS:
            raise ValueError(f"Tool {tool.name} has invalid risk {tool.risk!r}")
        if tool.name in self.tools:
            raise ValueError(f"Duplicate tool name {tool.name}")
        self.tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def available(self) -> list[Tool]:
        return [t for t in self.tools.values() if t.available(self.settings)]

    def schemas(self, ctx=None) -> list[dict]:
        return [t.schema() for t in self.available() if ctx is None or t.allowed_for(ctx)]


def discover() -> list[Tool]:
    found = []
    for mod in pkgutil.iter_modules(tools_pkg.__path__):
        if mod.name in _SKIP or mod.name.startswith("_"):
            continue
        try:
            module = importlib.import_module(f"app.tools.{mod.name}")
        except Exception:
            log.exception("Could not load tool module %s", mod.name)
            continue
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if issubclass(obj, Tool) and obj is not Tool and obj.__module__ == module.__name__ and obj.name:
                found.append(obj())
    return found
