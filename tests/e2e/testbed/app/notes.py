"""A notes book: notes with a title and a body, kept in insertion order (docs/themes/notes.md)."""

from __future__ import annotations

from dataclasses import dataclass, field

MAX_TITLE = 80  # R-NOTES-2


class NoteError(ValueError):
    """A note breaks a rule of docs/themes/notes.md."""


@dataclass(frozen=True)
class Note:
    id: int
    title: str
    body: str = ""


@dataclass
class Book:
    notes: list[Note] = field(default_factory=list)

    def add(self, title: str, body: str = "") -> Note:
        """A new note; its title is required (R-NOTES-1) and at most MAX_TITLE long (R-NOTES-2)."""
        title = title.strip()
        if not title:
            raise NoteError("a note needs a title (R-NOTES-1)")
        if len(title) > MAX_TITLE:
            raise NoteError(f"a title is at most {MAX_TITLE} characters (R-NOTES-2)")
        note = Note(id=len(self.notes) + 1, title=title, body=body)
        self.notes.append(note)
        return note

    def listing(self) -> list[str]:
        """One line per note, newest first (R-DISPLAY-1), the title only (R-DISPLAY-2)."""
        return [note.title for note in reversed(self.notes)]
