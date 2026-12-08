# /// script
# requires-python = ">=3.15"
# ///
import hashlib
import json
import os
import re
import sys
from pathlib import Path

RECORD = "AI_CREDIT_RECORD"
CO_AUTHOR = re.compile(r"co-authored-by:(?P<name>[^<]*)<(?P<address>[^<>]*)>\s*", re.IGNORECASE)
AI_NAME = re.compile(r"\b(?:claude\s+(?:opus|sonnet|haiku|fable|code)|codex|chatgpt|gpt-?\d|openai|anthropic)\b", re.IGNORECASE)
AI_ADDRESS = re.compile(r"[^@]*@(?:[\w-]+\.)*(?:anthropic|openai)\.com", re.IGNORECASE)
AI_PRODUCT = re.compile(r"\b(?:claude|codex|chatgpt|gpt-?\d|openai|anthropic|gemini|copilot)", re.IGNORECASE)
CREDIT = re.compile(
    r"\b(?:generated|prepared|written|created|made|produced|authored|drafted|built|coded|developed|assisted|helped)"
    r"\s+(?:with|by|using|via|through|in)\b|\bwith\s+(?:the\s+)?help\s+(?:of|from)\b|\bthanks\s+to\b|\bcourtesy\s+of\b",
    re.IGNORECASE,
)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
PLAIN_CREDIT = "I wrote this change with AI assistance and reviewed it."


def names_an_ai_as_co_author(line: str) -> bool:
    co_author = CO_AUTHOR.fullmatch(line)
    return co_author is not None and bool(AI_NAME.search(co_author["name"]) or AI_ADDRESS.fullmatch(co_author["address"].strip()))


def credits_an_ai_product(sentence: str) -> bool:
    credit = CREDIT.search(sentence)
    return credit is not None and AI_PRODUCT.search(sentence, credit.end()) is not None


def credits_an_ai(line: str) -> bool:
    return names_an_ai_as_co_author(line) or any(map(credits_an_ai_product, SENTENCE_END.split(line)))


def ai_credit_lines(message: str) -> list[str]:
    return [line for line in message.splitlines() if credits_an_ai(line)]


def refusal(lines: list[str]) -> str:
    quoted = "".join(f"  {line}\n" for line in lines)
    return (
        "Refused: this commit message credits a specific AI product, and this seat's commits never do:\n"
        f"{quoted}"
        "Nothing was committed. Run the same commit again without those lines. Do not skip this check with --no-verify.\n"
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
    lines = ai_credit_lines(message)
    record(message, lines)
    if lines:
        sys.stderr.write(refusal(lines))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
