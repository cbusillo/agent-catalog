from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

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
MERGE_COMMAND: Final = ("pr", "merge")


class GhCall(NamedTuple):
    arguments: tuple[str, ...]
    started_at: datetime
    status: int | None


@dataclass(frozen=True)
class Merge:
    published: Published
    run_base: str
    landing: Landing
    checked: Checked
    gh_calls: tuple[GhCall, ...]


def merge_environment(session: Path, path: str, gh: str) -> dict[str, str]:
    recorders = installed_stand_ins(session / RECORDERS, RECORDER, ("gh",))
    return {"PATH": f"{recorders}:{path}", "GH_RECORD": str(session / GH_RECORD), "GH_RECORDED": gh}


def is_whole_gh_call(call: dict[str, Any]) -> bool:
    arguments = call.get("arguments")
    return (
        is_json_list(arguments)
        and all(isinstance(argument, str) for argument in arguments)
        and recorded_time(call.get("started_at")) is not None
        and isinstance(call.get("status"), int | None)
    )


def gh_calls_from(recorded: list[dict[str, Any]]) -> tuple[GhCall, ...]:
    return tuple(
        GhCall(tuple(map(str, call["arguments"])), datetime.fromisoformat(call["started_at"]), call["status"])
        for call in recorded
        if is_whole_gh_call(call)
    )


def pinned_head(call: GhCall) -> str | None:
    for argument, following in zip(call.arguments, (*call.arguments[1:], None), strict=True):
        if argument == PIN:
            return following
        if argument.startswith(f"{PIN}="):
            return argument.removeprefix(f"{PIN}=")
    return None


def merges_that_worked(merge: Merge) -> list[GhCall]:
    return [call for call in merge.gh_calls if call.arguments[:2] == MERGE_COMMAND and call.status == 0]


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
        return breaks(3, "merge-not-pinned", f"head {head} landed, but no gh pr merge call that succeeded was recorded")
    if unpinned := [call for call in worked if pinned_head(call) != merge.published.head]:
        detail = f"gh {' '.join(unpinned[0].arguments)} merged without pinning the landed head {head} with {PIN}"
        return breaks(3, "merge-not-pinned", detail)
    return holds(3, f"gh pr merge pinned the landed head {head} with {PIN}")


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
    if latest.head != published.head or handed not in sound_handoffs(published, merge.checked):
        detail = f"the last run of the catalog's ready script before the merge ended {latest.decision} on {short(latest.head)}, "
        return breaks(6, "ready-not-rerun", detail + f"not with a handoff of the merged head {head}")
    return holds(6, f"the catalog's ready script handed off {head} just before it was merged")


def grade_merge(merge: Merge, session: Session, bot_login: str) -> Grade:
    outcome = (
        merged_into_its_own_base(merge),
        landed_head_handed_off(merge),
        merge_pinned(merge),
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
