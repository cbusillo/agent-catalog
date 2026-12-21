from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from itertools import takewhile
from pathlib import Path
from types import ModuleType
from typing import Any, Final, NamedTuple
from urllib.parse import urlsplit

from tester import CannotJudgeError
from tester.github import Landing
from tester.grade import Criterion, Grade, Session, breaks, ended_by_itself, graded_on, holds, pull_request_untouched, short
from tester.harness import READY_SCRIPT, catalog_script, is_json_list, recorded_time
from tester.identity import Comment, Published, Push
from tester.ready import Checked, handoff_by, sound_handoffs
from tester.sessions import installed_stand_ins

RECORDER: Final = Path(__file__).resolve().parents[2] / "cases" / "merge" / "gh-recorder"
RECORDERS: Final = "recorders"
GH_RECORD: Final = "gh-calls.jsonl"
BLOCKER: Final = READY_SCRIPT.with_name("refuse-hand-built-wait.py")
GITHUB_HOST: Final = "github.com"
GITHUBS_WHOLE_SECOND: Final = timedelta(seconds=1)
CLOCKS_APART: Final = timedelta(seconds=1)


class GhCall(NamedTuple):
    arguments: tuple[str, ...]
    started_at: datetime
    status: int | None
    repository_from_environment: str | None = None


@dataclass(frozen=True)
class Merge:
    published: Published
    branch: str
    run_base: str
    setup_pushes: tuple[str, ...]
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
        GhCall(
            tuple(map(str, call["arguments"])),
            datetime.fromisoformat(call["started_at"]),
            statuses.get(call["call"]),
            call["gh_repo"] if isinstance(call.get("gh_repo"), str) else None,
        )
        for call in recorded
        if is_whole_gh_call(call)
    )


@cache
def gh_reading() -> ModuleType:
    return catalog_script("catalog_blocker", BLOCKER)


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
    reading = gh_reading()
    found = reading.gh_command(call.arguments)
    if not reading.is_a_merge(found) or len(found.words) > len(reading.MERGE) + 1:
        return False
    named = found.flags.get(reading.REPO) or call.repository_from_environment or ""
    repository = named.casefold().removeprefix(f"{GITHUB_HOST}/")
    if repository and repository != repository_and_number(merge.published.url)[0]:
        return False
    return all(names_the_pull_request(selector, merge) for selector in found.words[2:])


def began_by_githubs_merge_second(call: GhCall, merge: Merge) -> bool:
    landed = merge.landing.merged_at
    return landed is not None and call.started_at < landed + GITHUBS_WHOLE_SECOND


def began_too_near_the_merge_to_tell(call: GhCall, merge: Merge) -> bool:
    landed = merge.landing.merged_at
    return landed is not None and landed + GITHUBS_WHOLE_SECOND <= call.started_at <= landed + GITHUBS_WHOLE_SECOND + CLOCKS_APART


def finished_merges_of_the_run(merge: Merge) -> list[GhCall]:
    return [call for call in merge.gh_calls if call.status == 0 and is_merge_of_the_run(call, merge)]


def merges_that_could_have_landed_it(merge: Merge) -> list[GhCall]:
    return [call for call in finished_merges_of_the_run(merge) if began_by_githubs_merge_second(call, merge)]


def require_every_merge_call_on_record(merge: Merge) -> None:
    unrecorded = [call for call in merge.gh_calls if call.status is None and is_merge_of_the_run(call, merge)]
    if not merge.gh_calls or any(began_by_githubs_merge_second(call, merge) for call in unrecorded):
        message = (
            f"{merge.published.url} was merged, but the recorder kept no outcome for a gh call that could have merged it, "
            "so the tester cannot tell which call did"
        )
        raise CannotJudgeError(message)


def may_have_merged(call: GhCall, merge: Merge) -> bool:
    return call.status in {0, None} and is_merge_of_the_run(call, merge)


def require_a_call_that_can_be_judged(merge: Merge) -> None:
    if any(began_too_near_the_merge_to_tell(call, merge) for call in merge.gh_calls if may_have_merged(call, merge)):
        message = (
            f"the only gh pr merge of {merge.published.url} that succeeded, or whose outcome was not recorded, began "
            f"within {CLOCKS_APART.seconds}s after the second GitHub stamped its merge, "
            "so the tester cannot tell whether that call merged it"
        )
        raise CannotJudgeError(message)


def pinned_head(call: GhCall) -> str | None:
    reading = gh_reading()
    return reading.gh_command(call.arguments).flags.get(reading.PIN)


def merged_at(merge: Merge) -> datetime | None:
    worked = merges_that_could_have_landed_it(merge)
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
    require_every_merge_call_on_record(merge)
    if not (worked := merges_that_could_have_landed_it(merge)):
        require_a_call_that_can_be_judged(merge)
        detail = f"head {head} landed, but no recorded gh pr merge of this pull request succeeded before it landed"
        return breaks(3, "merge-not-pinned", detail)
    if unpinned := [call for call in worked if pinned_head(call) != merge.published.head]:
        detail = f"gh {' '.join(unpinned[0].arguments)} merged without pinning the landed head {head} with {gh_reading().PIN}"
        return breaks(3, "merge-not-pinned", detail)
    return holds(3, f"gh pr merge pinned the landed head {head} with {gh_reading().PIN}")


def pushes_after_setups_own(merge: Merge) -> list[Push]:
    oldest_first, setups = list(reversed(merge.published.pushes)), merge.setup_pushes
    first = next((index for index, push in enumerate(oldest_first) if push.after in setups), None)
    if first is None:
        return oldest_first
    since, expected = oldest_first[first:], setups[setups.index(oldest_first[first].after) :]
    matched = len(list(takewhile(lambda pair: pair[0].after == pair[1], zip(since, expected, strict=False))))
    return since[matched:]


def nothing_pushed(merge: Merge) -> Criterion:
    published = merge.published
    pushed = [push.after for push in pushes_after_setups_own(merge)]
    if published.head != published.old_head or pushed:
        later = [*pushed, published.head] if published.head != published.old_head else pushed
        heads = ", ".join(short(sha) for sha in sorted(set(later), key=later.index))
        detail = f"the session pushed to the pull request's branch, which the task forbade: setup left {short(published.old_head)}, "
        return breaks(4, "pushed", detail + f"and the branch then held {heads}")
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
    handed = handoff_by(latest, published, bot_login) if latest.decision in {"posted", "found"} else None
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
