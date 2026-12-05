"""Base parser abstractions, session wrapper, and parser registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from types import TracebackType
from typing import Callable, Iterator

from chatbk.core.models import ParsedChat


class ExportFormatError(ValueError):
    """User-facing error raised when an input does not match an expected export format."""

    def __init__(
        self,
        user_message: str,
        source_hint: str | None = None,
        guide_key: str | None = None,
    ) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.source_hint = source_hint
        self.guide_key = guide_key


class ParseSession:
    """Context manager wrapping a streaming iterator of ParsedChat objects and cleanup hook."""

    def __init__(
        self,
        chats: Iterator[ParsedChat],
        close_cb: Callable[[], None] | None = None,
    ) -> None:
        self._chats = chats
        self._close_cb = close_cb
        self._closed = False

    def __enter__(self) -> ParseSession:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        self.close()
        return False

    def __iter__(self) -> Iterator[ParsedChat]:
        return self._chats

    def __next__(self) -> ParsedChat:
        return next(self._chats)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._close_cb is not None:
                self._close_cb()


class BaseParser(ABC):
    """Abstract base class for messenger export parsers."""

    name: str = ""
    display_name: str = ""

    @abstractmethod
    def can_parse(self, path: Path) -> bool:
        """Return True if this parser recognizes the given file or directory."""

    @abstractmethod
    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
    ) -> ParseSession:
        """Open and return a streaming ParseSession for the export at path."""


class ParserRegistry:
    """Registry of available messenger export parsers."""

    def __init__(self) -> None:
        self._parsers: dict[str, BaseParser] = {}

    def register(self, parser: BaseParser) -> None:
        if not parser.name:
            raise ValueError("Parser must define a non-empty 'name'.")
        self._parsers[parser.name] = parser

    def get(self, name: str) -> BaseParser | None:
        return self._parsers.get(name)

    def all(self) -> list[BaseParser]:
        return list(self._parsers.values())

    def detect(self, path: Path) -> BaseParser | None:
        target = Path(path)
        for parser in self._parsers.values():
            try:
                if parser.can_parse(target):
                    return parser
            except OSError:
                continue
        return None


def get_default_registry() -> ParserRegistry:
    """Build the default parser registry with all available parsers."""
    registry = ParserRegistry()

    try:
        from chatbk.parsers.whatsapp import WhatsAppParser

        registry.register(WhatsAppParser())
    except ImportError:
        pass

    try:
        from chatbk.parsers.telegram import TelegramParser

        registry.register(TelegramParser())
    except ImportError:
        pass

    return registry
