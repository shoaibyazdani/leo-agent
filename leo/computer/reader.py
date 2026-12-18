"""Read the screen into an element table with a vision model.

When the accessibility table is unavailable (or the app exposes nothing), the
planner can still aim at what it sees: one model call turns the screenshot
into numbered elements (role, name, box), the same shape the AX table has, so
every element command (`press #3`, `type #7 "..."`) works unchanged and the
safety gate's name floor reads a real target name.

The model's reply is untrusted app-derived text: rows are validated, capped
and clamped to the frame, and a malformed reply yields no table rather than a
made-up one.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..contracts import ChatMessage, ModelProvider, ModelRequest
from .elements import MAX_ELEMENTS, TEXT_KEYS, ElementTable
from .types import Frame

_PROMPT = """You read a screenshot for an agent that will act on it.
List the interactive elements you can see, topmost and most useful first:
buttons, links, text fields, menus, checkboxes, tabs, list items.
Reply with ONLY a JSON object:
{"elements": [{"role": "AXButton", "title": "Save", "x": 10, "y": 20, "w": 80, "h": 24}]}
x, y, w, h are pixels in this screenshot (origin top-left). Use the
accessibility role names (AXButton, AXLink, AXTextField, AXTextArea,
AXCheckBox, AXMenuItem, AXTab, AXStaticText) and the visible label as title.
Include at most 60 elements, and never invent one you cannot see."""


class ModelScreenReader:
    """:class:`ElementTable` source backed by a LEO vision model."""

    def __init__(
        self,
        provider: ModelProvider,
        *,
        model: str | None = None,
        max_elements: int = 60,
    ):
        self.provider = provider
        self.model = model
        self.max_elements = max(1, min(int(max_elements), MAX_ELEMENTS))
        self.name = f"reader:{getattr(provider, 'name', 'provider')}"

    async def read(self, frame: Frame) -> ElementTable | None:
        request = ModelRequest(
            model=self.model,
            messages=[
                ChatMessage(role="system", content=_PROMPT),
                ChatMessage(
                    role="user",
                    content=f"Screenshot: {frame.width}x{frame.height} px",
                    images=[
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": frame.mime,
                                "data": frame.b64(),
                            },
                        }
                    ],
                ),
            ],
            max_tokens=1500,
            temperature=0,
            task_category="computer-reader",
        )
        raw = "".join([chunk async for chunk in self.provider.stream(request)]).strip()
        return self._table(raw, frame)

    def _table(self, raw: str, frame: Frame) -> ElementTable | None:
        if raw.startswith("```") and raw.endswith("```"):
            raw = raw[3:-3].removeprefix("json").strip()
        try:
            rows = json.loads(raw).get("elements")
        except (ValueError, TypeError, AttributeError):
            return None
        if not isinstance(rows, list):
            return None
        elements: dict[int, dict[str, Any]] = {}
        for row in rows:
            if len(elements) >= self.max_elements:
                break
            if not isinstance(row, dict):
                continue
            role = _text(row.get("role"))
            try:
                x, y, w, h = (int(row.get(k) or 0) for k in ("x", "y", "w", "h"))
            except (TypeError, ValueError):
                continue
            if not role or w <= 0 or h <= 0:
                continue
            # Clamp to the frame: nothing the screenshot does not show may
            # reach the model through the table.
            x = min(max(x, 0), frame.width - 1)
            y = min(max(y, 0), frame.height - 1)
            w = min(w, frame.width - x)
            h = min(h, frame.height - y)
            el: dict[str, Any] = {"role": role[:64], "x": x, "y": y, "w": w, "h": h}
            for key in TEXT_KEYS:
                value = _text(row.get(key))
                if value:
                    el[key] = value[:200]
            elements[len(elements) + 1] = el
        if not elements:
            return None
        return ElementTable("lm1", 0, frame.width, frame.height, elements)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    printable = "".join(ch for ch in value if ch.isprintable())
    return re.sub(r"\s+", " ", printable).strip()
