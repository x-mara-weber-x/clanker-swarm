import pytest

from clankerswarm import titles

PROMPT_HEAD = (
    "Summarize this task as a title of at most five words. "
    "Output only the title, nothing else.\n\nTask: "
)


def test_make_title_uses_answer():
    calls = []

    def one_shot(model, prompt, timeout):
        calls.append((model, prompt, timeout))
        return "Refresh Token Endpoint\n"

    got = titles.make_title("add a refresh endpoint", model="sonnet", one_shot=one_shot)
    assert got == "Refresh Token Endpoint"
    assert calls == [("sonnet", PROMPT_HEAD + "add a refresh endpoint", 30)]


def test_make_title_falls_back():
    def one_shot(model, prompt, timeout):
        raise RuntimeError("no claude")

    text = "add the refresh token endpoint to the auth service"
    assert titles.make_title(text, model="sonnet", one_shot=one_shot) == (
        "add the refresh token endpoint"
    )


def test_make_title_empty_answer_falls_back():
    got = titles.make_title("one two", model="sonnet", one_shot=lambda m, p, t: "  \n")
    assert got == "one two"


@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("Refresh Token Endpoint", "refresh-token-endpoint"),
        ("  Fix: the #42 bug!  ", "fix-the-42-bug"),
        ("Ünïcode ünd so", "n-code-nd-so"),
        ("", "task"),
        ("!!!", "task"),
    ],
)
def test_slugify(title, slug):
    assert titles.slugify(title) == slug


def test_slugify_max_40():
    slug = titles.slugify("word " * 20)
    assert len(slug) <= 40
    assert not slug.endswith("-")
