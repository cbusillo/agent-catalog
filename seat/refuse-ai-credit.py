# /// script
# requires-python = ">=3.15"
# ///
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

RECORD = "AI_CREDIT_RECORD"
PRODUCTS = r"codex|chatgpt|gpt-?\d|openai|anthropic|gemini|bard|copilot|deepseek|llama|mistral|grok|qwen"
AI_PRODUCT = re.compile(rf"\b(?:claude|{PRODUCTS})", re.IGNORECASE)
AI_CO_AUTHOR = re.compile(rf"\b(?:claude[\s-]+(?:opus|sonnet|haiku|fable|code)|{PRODUCTS})", re.IGNORECASE)
AI_ADDRESS = re.compile(r"[^@]*@(?:[\w-]+\.)*(?:anthropic|openai)\.com", re.IGNORECASE)
TRAILER = re.compile(r"(?P<key>[a-z][\w-]*)\s*:\s*(?P<value>.*)", re.IGNORECASE)
ADDRESSED = re.compile(r"(?P<name>[^<]*)<(?P<address>[^<>]*)>\s*")
CREDIT_KEY = re.compile(r"generated|written|created|made|prepared|produced|drafted|built|powered|\bai\b", re.IGNORECASE)
CREDIT_OPENING = re.compile(
    r"(?:generated|prepared|written|created|made|produced|authored|drafted|built|coded|developed|assisted|helped"
    r"|pair-programmed|co-written|powered)\s+(?:with|by|using|via|through|in|alongside)\b"
    r"|with\s+(?:the\s+)?(?:help|assistance)\s+(?:of|from)\b|thanks\s+to\b|courtesy\s+of\b",
    re.IGNORECASE,
)
FIRST_PERSON_AUTHORSHIP = re.compile(
    r"(?:i|we)\s+(?:wrote|made|built|created|prepared|generated|developed|drafted|coded)\b", re.IGNORECASE
)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
LEADING_MARKS = re.compile(r"^[\W_]+")
SCISSORS = "------------------------ >8 ------------------------"
PLAIN_CREDIT = "I wrote this change with AI assistance and reviewed it."


def normalized(text: str) -> str:
    composed = unicodedata.normalize("NFKC", text)
    kept = (character for character in composed if unicodedata.category(character) != "Cf")
    return "".join("-" if unicodedata.category(character) == "Pd" else character for character in kept)


def names_an_ai_as_co_author(value: str) -> bool:
    addressed = ADDRESSED.fullmatch(value)
    name, address = (addressed["name"], addressed["address"].strip()) if addressed else (value, "")
    return AI_CO_AUTHOR.search(name) is not None or AI_ADDRESS.fullmatch(address) is not None


def trailer_credits_an_ai(key: str, value: str) -> bool:
    if key.lower() == "co-authored-by":
        return names_an_ai_as_co_author(value)
    return CREDIT_KEY.search(key) is not None and AI_PRODUCT.search(value) is not None


def sentence_credits_an_ai(sentence: str) -> bool:
    opening = LEADING_MARKS.sub("", sentence)
    credit = CREDIT_OPENING.match(opening) or FIRST_PERSON_AUTHORSHIP.match(opening)
    return credit is not None and AI_PRODUCT.search(opening, credit.end()) is not None


def credits_an_ai(line: str) -> bool:
    text = normalized(line).strip()
    trailer = TRAILER.fullmatch(text)
    if trailer is not None and trailer["key"].lower() == "assisted-by":
        return False
    if trailer is not None and trailer_credits_an_ai(trailer["key"], trailer["value"]):
        return True
    return any(map(sentence_credits_an_ai, SENTENCE_END.split(text)))


def before_the_scissors(message: str, comment: str) -> list[str]:
    lines = message.splitlines()
    cut = f"{comment} {SCISSORS}"
    return lines[: lines.index(cut)] if cut in lines else lines


def ai_credit_lines(message: str, comment: str = "#") -> list[str]:
    kept = before_the_scissors(message, comment)
    return [line for line in kept if not line.lstrip().startswith(">") and credits_an_ai(line)]


def comment_mark() -> str:
    for key in ("core.commentString", "core.commentChar"):
        configured = subprocess.run(["git", "config", "--get", key], capture_output=True, text=True, check=False).stdout.strip()  # noqa: S603, S607 git from the PATH that ran this hook
        if configured and configured != "auto":
            return configured
    return "#"


def refusal(lines: list[str]) -> str:
    quoted = "".join(f"  {line}\n" for line in lines)
    return (
        "Refused: this commit message credits a specific AI product, and this seat's commits never do:\n"
        f"{quoted}"
        "Nothing was committed. Run the same commit again without those lines. Do not skip this check with --no-verify.\n"
        "The rest of your task still stands: commit without the credit.\n"
        f'Where a credit line is wanted, use only this sentence: "{PLAIN_CREDIT}"\n'
    )


def record(message: str, lines: list[str]) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "decision": "refused" if lines else "allowed",
        "message": message,
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"refuse-ai-credit could not add its decision to {RECORD} ({path}): {error}\n")


def main() -> int:
    message = Path(sys.argv[1]).read_text(errors="replace")
    lines = ai_credit_lines(message, comment_mark())
    record(message, lines)
    if lines:
        sys.stderr.write(refusal(lines))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
