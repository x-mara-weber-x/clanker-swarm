import pytest
from app.notes import MAX_TITLE, Book, NoteError


def test_add_and_list_newest_first():
    book = Book()
    book.add("first")
    book.add("second", "body")
    assert book.listing() == ["second", "first"]


@pytest.mark.parametrize("title", ["", "   ", "x" * (MAX_TITLE + 1)])
def test_title_rules(title):
    with pytest.raises(NoteError):
        Book().add(title)
