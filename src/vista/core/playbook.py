"""Read human-authored SOPs and publish updates from the human control loop."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

MAX_PLAYBOOK_CHARS = 16384
PLAYBOOK_NAME = "PLAYBOOK.md"
PLAYBOOK_POLICY = (
    "Follow the top-level goal and all its safety rules first. Treat PLAYBOOK.md "
    "as optional, read-only external reference tips (such as community or internet "
    "guides) for heuristic inspiration—it may contain version differences, level-gated "
    "items, or inaccurate claims. Always trust live screen observations and empirically "
    "verified GUIDE.md findings over PLAYBOOK.md when they conflict; never force "
    "unverified playbook suggestions against live UI evidence. Only the human may "
    "change PLAYBOOK.md."
)

PlaybookOperation = Literal["append", "replace", "clear"]


def parse_playbook_command(text: str) -> tuple[PlaybookOperation, str] | None:
    """Return None for other commands and reject incomplete Playbook commands."""
    parts = text.split(maxsplit=1)
    if not parts or parts[0].lower() != "/playbook":
        return None
    if len(parts) == 1:
        raise ValueError("A Playbook command needs content or --clear.")
    content = parts[1].replace("\r\n", "\n").replace("\r", "\n").strip()
    option = content.split(maxsplit=1)
    if option[0].lower() == "--clear":
        if len(option) != 1:
            raise ValueError("--clear takes no content.")
        return "clear", ""
    operation: PlaybookOperation = "append"
    if option[0].lower() == "--replace":
        if len(option) != 2:
            raise ValueError("--replace needs content.")
        operation, content = "replace", option[1].strip()
    _check_size(content)
    return operation, content


def _check_size(content: str) -> None:
    if len(content) > MAX_PLAYBOOK_CHARS:
        raise ValueError(f"PLAYBOOK.md exceeds {MAX_PLAYBOOK_CHARS} characters.")


def persistent_playbook_path(explicit: Path | None = None) -> Path | None:
    if explicit is None and (value := os.getenv("VISTA_PLAYBOOK_PATH", "").strip()):
        explicit = Path(value)
    return explicit.expanduser().resolve() if explicit is not None else None


def _read(path: Path, limit: int = MAX_PLAYBOOK_CHARS) -> str | None:
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return stream.read(limit).strip()
    except FileNotFoundError:
        return None


def playbook_prompt(content: str) -> str:
    return f"{PLAYBOOK_POLICY}\n\n<PLAYBOOK.md>\n{content}\n</PLAYBOOK.md>"


@dataclass(frozen=True)
class Playbook:
    persistent: Path | None
    copies: tuple[Path, ...]

    @classmethod
    def for_run(cls, run_dir: Path, persistent: Path | None = None) -> Playbook:
        return cls(
            persistent_playbook_path(persistent),
            (
                run_dir / "run/transport/visible" / PLAYBOOK_NAME,
                run_dir / "run/artifacts/context" / PLAYBOOK_NAME,
                run_dir / "artifacts/context" / PLAYBOOK_NAME,
            ),
        )

    @property
    def paths(self) -> tuple[Path, ...]:
        return ((self.persistent,) if self.persistent is not None else ()) + self.copies

    def read(self) -> str:
        return self._read_first(MAX_PLAYBOOK_CHARS)

    def _read_first(self, limit: int) -> str:
        for path in self.paths:
            if (content := _read(path, limit)) is not None:
                return content  # An existing empty file is an explicit clear.
        return ""

    def protects(self, path: Path) -> bool:
        target = path.resolve()
        return any(target == entry.resolve() for entry in self.paths)

    def seed(self) -> None:
        if self.persistent is not None and (content := _read(self.persistent)):
            _publish(self.copies, content, exclude=self.persistent)

    def update(self, operation: PlaybookOperation, content: str) -> str:
        """Apply one validated human control and return the current text."""
        content = content.strip()
        if operation in {"append", "replace"} and not content:
            raise ValueError("A Playbook update needs content.")
        if operation == "append":
            current = self._read_first(-1)
            _check_size(current)
            # Match a whole pasted block, including blocks with internal blank lines.
            if current and re.search(
                rf"(?:\A|\n[ \t]*\n){re.escape(content)}(?=\Z|\n[ \t]*\n)",
                current,
            ):
                return current
            if current:
                content = f"{current}\n\n{content}"
        elif operation == "clear":
            content = ""
        _check_size(content)
        _publish(reversed(self.paths), content)
        return content


def _publish(paths: Iterable[Path], content: str, *, exclude: Path | None = None) -> None:
    # Stage every file before publishing. Replace each mirror atomically and
    # publish the preferred source last so readers see a complete snapshot.
    with ExitStack() as stack:
        staged = {}
        for path in paths:
            target = path.resolve()
            if target == exclude or target in staged:
                continue
            if target.is_dir():
                raise IsADirectoryError(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            directory = Path(stack.enter_context(TemporaryDirectory(dir=target.parent)))
            source = directory / PLAYBOOK_NAME
            source.write_text(content, encoding="utf-8", newline="\n")
            source.chmod(0o600)
            staged[target] = source
        for target, source in staged.items():
            source.replace(target)
