import json
import re
from collections.abc import Iterator
from typing import Any, Final, NamedTuple

lazy from markdown_it import MarkdownIt

from gh_as_bot.given import read_named
from gh_as_bot.stop import StoppedError

POSTS: Final = frozenset(
    {f"{kind} {verb}" for kind in ("pr", "issue") for verb in ("create", "new", "edit", "comment", "close", "reopen")}
    | {f"release {verb}" for verb in ("create", "new", "edit")}
    | {"pr review", "pr merge"}
)
TEXT_FLAGS: Final = ("--body", "-b", "--title", "-t", "--subject", "--notes", "-n")
COMMENT_FLAGS: Final = ("--comment", "-c")
TAKES_NO_COMMENT_TEXT: Final = "pr review"
FILE_FLAGS: Final = ("--body-file", "--notes-file", "-F")
RAW_FIELD_FLAGS: Final = ("--raw-field", "-f")
FIELD_FLAGS: Final = ("--field", "-F")
TEXT_FIELD: Final = re.compile(r"(?:.*\[)?(?:body|title)]?")
SHOWN_LINE_BREAK: Final = "\\n"
EXCERPT: Final = 60
HOW_TO_WRITE_IT: Final = (
    "Write the text with real line breaks into a file and pass the file (--body-file FILE, or -F body=@FILE for gh api). "
    f"Where the characters {SHOWN_LINE_BREAK} are meant, put them in `backticks`."
)


class Text(NamedTuple):
    given_by: str
    content: str


def command_words(arguments: list[str]) -> str:
    words: list[str] = []
    before = ""
    for argument in arguments:
        if not argument.startswith("-") and before not in {"-R", "--repo"}:
            words.append(argument)
        before = argument
    return " ".join(words[:2])


def values_of(flags: tuple[str, ...], arguments: list[str]) -> Iterator[tuple[str, str]]:
    followers: list[str] = [*arguments[1:], ""]
    for argument, following in zip(arguments, followers, strict=True):
        for flag in flags:
            joined = f"{flag}=" if flag.startswith("--") else flag
            if argument == flag:
                yield flag, following
            elif argument.startswith(joined):
                yield flag, argument.removeprefix(joined).removeprefix("=")


def read_text(name: str) -> str:
    return (read_named(name) or b"").decode(errors="replace")


def texts_in_json(name: str) -> list[str]:
    found: list[str] = []

    def collect(entry: dict[str, Any]) -> None:
        found.extend(value for key, value in entry.items() if key in {"body", "title"} and isinstance(value, str))

    try:
        json.loads(read_named(name) or b"null", object_hook=collect)
    except ValueError:
        return []
    return found


def texts_in_api_fields(arguments: list[str]) -> Iterator[Text]:
    for flags, reads_files in ((RAW_FIELD_FLAGS, False), (FIELD_FLAGS, True)):
        for flag, field in values_of(flags, arguments):
            key, _, value = field.partition("=")
            if TEXT_FIELD.fullmatch(key):
                content = read_text(value[1:]) if reads_files and value.startswith("@") else value
                yield Text(f"{flag} {key}", content)
    for flag, name in values_of(("--input",), arguments):
        yield from (Text(flag, content) for content in texts_in_json(name))


def posted_texts(arguments: list[str]) -> list[Text]:
    command = command_words(arguments)
    if command.split(" ")[0] == "api":
        return list(texts_in_api_fields(arguments))
    if command not in POSTS:
        return []
    text_flags = TEXT_FLAGS if command == TAKES_NO_COMMENT_TEXT else TEXT_FLAGS + COMMENT_FLAGS
    typed = [Text(flag, value) for flag, value in values_of(text_flags, arguments)]
    return typed + [Text(flag, read_text(name)) for flag, name in values_of(FILE_FLAGS, arguments)]


def broken_part(markdown: str) -> str | None:
    if SHOWN_LINE_BREAK not in markdown:
        return None
    for block in MarkdownIt("commonmark").parse(markdown):
        for piece in block.children or [block]:
            if piece.type in {"text", "html_block"} and SHOWN_LINE_BREAK in piece.content:
                return piece.content
    return None


def refuse_broken(texts: list[Text]) -> None:
    for text in texts:
        broken = broken_part(text.content)
        if broken is not None:
            start = max(0, broken.index(SHOWN_LINE_BREAK) - EXCERPT // 2)
            excerpt = broken[start : start + EXCERPT]
            what_failed = f"the text in {text.given_by} would show {SHOWN_LINE_BREAK} to its readers: {excerpt!r}"
            raise StoppedError(what_failed, HOW_TO_WRITE_IT)
