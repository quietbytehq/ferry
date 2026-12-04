"""Text helpers with no Qt imports (usable in tests and headless code)."""

from html import escape


def plain_tip(text) -> str:
    """A tooltip that shows text from a remote host literally (Qt would render HTML found in it) and wraps."""
    return f"<qt>{escape(str(text))}</qt>"
