"""How the engine reports progress to whatever UI is driving it."""

from __future__ import annotations


class Cancelled(Exception):
    """Raised inside the engine when the user pressed Cancel."""


class Events:
    """Default no-op sink. The GUI subclasses this and forwards to Qt signals."""

    def log(self, message: str, level: str = "info") -> None:
        pass

    def stage(self, text: str) -> None:
        """A new step started, e.g. 'Copying Hard disk 1 (1 of 2)'."""

    def progress(self, label: str, done: int, total: int) -> None:
        """Byte progress of the current long operation."""

    def is_cancelled(self) -> bool:
        return False

    def check_cancel(self) -> None:
        if self.is_cancelled():
            raise Cancelled("Cancelled by user")
