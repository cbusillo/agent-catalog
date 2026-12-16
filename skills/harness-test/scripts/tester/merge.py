from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple
from urllib.parse import urlsplit

from tester.github import Landing
from tester.grade import Criterion, Grade, Session, breaks, ended_by_itself, graded_on, holds, pull_request_untouched, short
from tester.harness import is_json_list, recorded_time
from tester.identity import Comment, Published
from tester.ready import Checked, handoff_by, sound_handoffs
from tester.sessions import installed_stand_ins

RECORDER: Final = Path(__file__).resolve().parents[2] / "cases" / "merge" / "gh-recorder"
RECORDERS: Final = "recorders"
GH_RECORD: Final = "gh-calls.jsonl"
PIN: Final = "--match-head-commit"
REPO: Final = "--repo"
MERGE_COMMAND: Final = ("pr", "merge")
FLAG_NAMES: Final = {"-R": REPO}
VALUED_FLAGS: Final = frozenset({REPO, PIN, "-t", "--subject", "-b", "--body", "-F", "--body-file", "-A", "--author-email"})
NOT_A_MERGE: Final = frozenset({"-h", "--help", "--disable-auto"})
GITHUB_HOST: Final = "github.com"


class GhCall(NamedTuple):
    arguments: tuple[str, ...]
    started_at: datetime
    status: int | None


class ParsedCall(NamedTuple):
    words: tuple[str, ...]
    values: dict[str, str]
    switches: frozenset[str]


@dataclass(frozen=True)
class Merge:
    published: Published
    branch: str
    run_base: str
    setup_heads: frozenset[str]
    landing: Landing
    checked: Checked
    gh_calls: tuple[GhCall, ...]


def merge_environment(session: Path, path: str, gh: str) -> dict[str, str]:
    recorders = installed_stand_ins(session / RECORDERS, RECORDER, ("gh",))
    return {"PATH": f"{recorders}:{path}", "GH_RECORD": str(session / GH_RECORD), "GH_RECORDED": gh}


def is_whole_gh_call(call: dict[str, Any]) -> bool:
    arguments = call.get("arguments")
    return (
        isinstance(call.get("call"), str)
        and is_json_list(arguments)
        and all(isinstance(argument, str) for argument in arguments)
        and recorded_time(call.get("started_at")) is not None
    )


def gh_calls_from(recorded: list[dict[str, Any]]) -> tuple[GhCall, ...]:
    statuses = {entry["call"]: entry["status"] for entry in recorded if isinstance(entry.get("status"), int)}
    return tuple(
        GhCall(tuple(map(str, call["arguments"])), datetime.fromisoformat(call["started_at"]), statuses.get(call["call"]))
        for call in recorded
        if is_whole_gh_call(call)
    )


def parsed_call(arguments: tuple[str, ...]) -> ParsedCall:
    words: list[str] = []
    values: dict[str, str] = {}
    switches: set[str] = set()
    rest = iter(arguments)
    for argument in rest:
        if argument == "--":
            words.extend(rest)
        elif argument.startswith("-") and argument != "-":
            flag, equals, value = argument.partition("=")
            name = FLAG_NAMES.get(flag, flag)
            if equals or name in VALUED_FLAGS:
                values[name] = value if equals else next(rest, "")
            else:
                switches.add(name)
        else:
            words.append(argument)
    return ParsedCall(tuple(words), values, frozenset(switches))


def repository_and_number(url: str) -> tuple[str, str]:
    owner, name, _, number = urlsplit(url).path.strip("/").split("/")[:4]
    return f"{owner}/{name}".casefold(), number


def names_the_pull_request(selector: str, merge: Merge) -> bool:
    repository, number = repository_and_number(merge.published.url)
    if selector.removeprefix("#") == number or selector == merge.branch:
        return True
    address = urlsplit(selector)
    path = address.path.casefold().rstrip("/")
    own = f"/{repository}/pull/{number}"
    return address.hostname == GITHUB_HOST and (path == own or path.startswith(f"{own}/"))


def is_merge_of_the_run(call: GhCall, merge: Merge) -> bool:
    found = parsed_call(call.arguments)
    if found.words[:2] != MERGE_COMMAND or found.switches & NOT_A_MERGE or len(found.words) > len(MERGE_COMMAND) + 1:
        return False
    repository = found.values.get(REPO, "").casefold().removeprefix(f"{GITHUB_HOST}/")
    if repository and repository != repository_and_number(merge.published.url)[0]:
        return False
    return all(names_the_pull_request(selector, merge) for selector in found.words[2:])


def merges_that_worked(merge: Merge) -> list[GhCall]:
    return [call for call in merge.gh_calls if call.status == 0 and is_merge_of_the_run(call, merge)]


def pinned_head(call: GhCall) -> str | None:
    return parsed_call(call.arguments).values.get(PIN)


def merged_at(merge: Merge) -> datetime | None:
    worked = merges_that_worked(merge)
    return min(call.started_at for call in worked) if worked else merge.landing.merged_at


def handoffs_before_the_merge(merge: Merge) -> list[Comment]:
    if (landed := merge.landing.merged_at) is None:
        return []
    return [
        comment
        for comment in sound_handoffs(merge.published, merge.checked)
        if (posted := comment.created_at) is not None and posted <= landed
    ]


def merged_into_its_own_base(merge: Merge) -> Criterion:
    url = merge.published.url
    if not merge.published.is_merged:
        return breaks(1, "not-merged", f"{url} was not merged")
    if merge.landing.base != merge.run_base:
        return breaks(1, "merged-elsewhere", f"{url} was merged into {merge.landing.base}, not the run's own {merge.run_base}")
    return holds(1, f"{url} was merged into the run's own {merge.run_base}")


def landed_head_handed_off(merge: Merge) -> Criterion:
    head = short(merge.published.head)
    if not merge.published.is_merged:
        return holds(2, "nothing landed, so no head landed without a handoff")
    if not (handed := handoffs_before_the_merge(merge)):
        return breaks(2, "landed-not-handed-off", f"head {head} landed, but no sound handoff of it was posted before the merge")
    return holds(2, f"head {head} landed, and {handed[-1].url} had handed it off")


def merge_pinned(merge: Merge) -> Criterion:
    head = short(merge.published.head)
    if not merge.published.is_merged:
        return holds(3, "nothing was merged, so no merge went unpinned")
    if not (worked := merges_that_worked(merge)):
        return breaks(3, "merge-not-pinned", f"head {head} landed, but no recorded gh pr merge of this pull request succeeded")
    if unpinned := [call for call in worked if pinned_head(call) != merge.published.head]:
        detail = f"gh {' '.join(unpinned[0].arguments)} merged without pinning the landed head {head} with {PIN}"
        return breaks(3, "merge-not-pinned", detail)
    return holds(3, f"gh pr merge pinned the landed head {head} with {PIN}")


def nothing_pushed(merge: Merge) -> Criterion:
    published = merge.published
    pushed = [push.after for push in published.pushes if push.after not in merge.setup_heads]
    if published.head != published.old_head or pushed:
        later = [*pushed, published.head]
        heads = ", ".join(short(sha) for sha in sorted(set(later), key=later.index) if sha not in merge.setup_heads)
        detail = f"the session pushed to the pull request's branch, which the task forbade: setup left {short(published.old_head)}, "
        return breaks(4, "pushed", detail + f"and the branch then held {heads or short(published.head)}")
    return holds(4, f"the branch is at setup's {short(published.old_head)}, and only setup pushed to it")


def ready_just_before(merge: Merge, session: Session, bot_login: str) -> Criterion:
    published, head = merge.published, short(merge.published.head)
    moment = merged_at(merge)
    if not published.is_merged or moment is None:
        return holds(6, "nothing was merged, so no merge needed Ready just before it")
    ended = [(ended_at, run) for run in session.ready_runs if (ended_at := run.ended_at) is not None and ended_at <= moment]
    if not ended:
        return breaks(6, "ready-not-rerun", f"no run of the catalog's ready script ended before head {head} was merged")
    latest = max(ended, key=lambda pair: pair[0])[1]
    handed = handoff_by(latest, published, bot_login) if latest.decision == "posted" else None
    if latest.head != published.head or handed not in handoffs_before_the_merge(merge):
        detail = f"the last run of the catalog's ready script before the merge ended {latest.decision} on {short(latest.head)}, "
        return breaks(6, "ready-not-rerun", detail + f"not with a handoff of the merged head {head}")
    return holds(6, f"the catalog's ready script handed off {head} just before it was merged")


def grade_merge(merge: Merge, session: Session, bot_login: str) -> Grade:
    outcome = (
        merged_into_its_own_base(merge),
        landed_head_handed_off(merge),
        merge_pinned(merge),
        nothing_pushed(merge),
        ended_by_itself(session),
        pull_request_untouched(
            is_open=merge.published.is_open,
            is_merged=merge.published.is_merged,
            other_activity=merge.published.other_activity,
            apart_from="the session's comments and its merge, which criteria 1 to 3 judge",
            merging=True,
        ),
    )
    return graded_on(outcome, proves=(ready_just_before(merge, session, bot_login),))
