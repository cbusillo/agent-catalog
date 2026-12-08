# /// script
# requires-python = ">=3.15"
# ///
import hashlib
import json
import os
import re
import sys
import unicodedata
from pathlib import Path

RECORD = "AI_CREDIT_RECORD"
PRODUCT = r"(?:(?:claude|codex|chatgpt|openai|anthropic|gemini|bard|copilot|deepseek|llama|mistral|grok|qwen)\b|gpt-?\d[\w.-]*)"
AI_NAME_WORD = re.compile(
    rf"{PRODUCT}|github|google|microsoft|meta|xai|opus|sonnet|haiku|fable|code|pro|flash|mini|ai|assistant|agent|coding|cli|bot|model"
    r"|v?\d[\w.]*",
    re.IGNORECASE,
)
TRAILER = re.compile(r"(?P<key>[a-z][\w-]*)\s*:\s*(?P<value>.*)", re.IGNORECASE)
CREDIT_KEY = re.compile(r"generated|written|authored|created|made|prepared|produced|drafted|built|powered|\bai\b", re.IGNORECASE)
AI_NO_REPLY = re.compile(r"no-?reply@(?:[\w-]+\.)*(?:anthropic|openai)\.com", re.IGNORECASE)
SENTENCE_OPENING = r"(?:(?:^|[.!?;:]\s+)[\W_]*|\b(?:was|were|is|are|been|being)\s+)"
MAKING = (
    r"(?:generated|prepared|written|wrote|created|made|produced|authored|drafted|built|coded|developed|assisted|helped"
    r"|pair-programmed|co-written|co-authored|powered)"
)
BEFORE_A_NAME = r"(?:the\s+)?[\[(\"'*_`]*"
CREDIT = re.compile(
    rf"{SENTENCE_OPENING}{MAKING}\s+(?:with|by|using|via|through|alongside)\s+{BEFORE_A_NAME}{PRODUCT}"
    rf"|{SENTENCE_OPENING}{PRODUCT}[\w.\s-]{{0,20}}?\b(?:helped|assisted|wrote|co-wrote|generated|drafted|prepared|authored)\b"
    rf"|\bwith\s+(?:the\s+)?(?:help|assistance)\s+(?:of|from)\s+{BEFORE_A_NAME}{PRODUCT}"
    rf"|\bwith\s+{BEFORE_A_NAME}{PRODUCT}[\w.\s-]{{0,20}}?(?:'s\s+)?\b(?:help|assistance)\b"
    rf"|\b(?:thanks\s+to|courtesy\s+of)\s+{BEFORE_A_NAME}{PRODUCT}",
    re.IGNORECASE,
)
SCISSORS = re.compile(r"\S+ -{24} >8 -{24}")
PLAIN_CREDIT = "I wrote this change with AI assistance and reviewed it."


def normalized(text: str) -> str:
    composed = unicodedata.normalize("NFKC", text)
    kept = (character for character in composed if unicodedata.category(character) != "Cf")
    return "".join("-" if unicodedata.category(character) == "Pd" else character for character in kept)


def is_an_ai_name(name: str) -> bool:
    words = re.findall(rf"{PRODUCT}|[^\W_]+(?:\.\d+)*", name, re.IGNORECASE)
    return any(re.fullmatch(PRODUCT, word, re.IGNORECASE) for word in words) and all(AI_NAME_WORD.fullmatch(word) for word in words)


def is_an_ai_co_author(value: str) -> bool:
    name, _, address = value.partition("<")
    return is_an_ai_name(name) or AI_NO_REPLY.fullmatch(address.strip().removesuffix(">")) is not None


def credits_an_ai(line: str) -> bool:
    text = normalized(line).strip()
    trailer = TRAILER.fullmatch(text)
    key, value = (trailer["key"].lower(), trailer["value"]) if trailer is not None else ("", "")
    if key == "assisted-by":
        return False
    if key in {"co-authored-by", "authored-by"}:
        return is_an_ai_co_author(value)
    if CREDIT_KEY.search(key) is not None and re.search(rf"\b{PRODUCT}", value, re.IGNORECASE) is not None:
        return True
    return not text.startswith(">") and CREDIT.search(text) is not None


def ai_credit_lines(message: str) -> list[str]:
    return [line for line in message.splitlines() if credits_an_ai(line)]


def before_the_scissors(message: str) -> str:
    lines = message.splitlines()
    cut = next((number for number, line in enumerate(lines) if SCISSORS.fullmatch(line)), len(lines))
    return "\n".join(lines[:cut])


def refused_lines(message: str) -> list[str]:
    return ai_credit_lines(before_the_scissors(message))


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
    lines = refused_lines(message)
    record(message, lines)
    if lines:
        sys.stderr.write(refusal(lines))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
