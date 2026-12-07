"""Scripted offline voice mock for design and flow tests.

This is not a production plugin. listen_text() and speak() are proposals for
testing only; the current VOICE_PROTOCOL.md contract remains unchanged.
"""

from __future__ import annotations

from collections.abc import Iterable


class ScriptedVoice:
    def __init__(self, utterances: Iterable[str | None]):
        self._utterances = iter(utterances)
        self.prompts: list[str] = []
        self.announcements: list[str] = []

    def speak(self, text: str) -> None:
        self.announcements.append(text)

    def listen(self, prompt: str, choices: list[str]) -> dict[str, object]:
        self.prompts.append(prompt)
        text = self._next_utterance()
        if text is None:
            return {"ok": False, "message": "Mock input exhausted"}
        choice = next(
            (item for item in choices if text.casefold() == item.casefold()),
            None,
        )
        return {"ok": True, "choice": choice, "text": text}

    def listen_text(self, prompt: str) -> dict[str, object]:
        self.prompts.append(prompt)
        text = self._next_utterance()
        if text is None:
            return {"ok": False, "message": "Mock input exhausted"}
        return {"ok": True, "text": text}

    def _next_utterance(self) -> str | None:
        try:
            text = next(self._utterances)
        except StopIteration:
            return None
        if not isinstance(text, str) or not text.strip():
            return None
        return text.strip()
