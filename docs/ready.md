# Ready: known limits

What the checks watch's [`ready.py`](../skills/checks-watch/SKILL.md) and the tester's `ready` case do not guard, and why.

## The script

- **Another actor in the same seconds.** Ready reads the pull request again just before it posts and refuses if the head, base, state, draft flag or conflict changed. A push or retarget in the second between that read and the post is not seen. The comment names the full SHA, and the merge is made with `gh pr merge URL --merge --match-head-commit SHA`, so GitHub refuses to merge any other head. The match flag does not choose the pull request, so the merge names it by URL.
- **A local check, not a guard.** Ready compares the head with each local branch named for the pull request's branch or tracking it. It refuses when such a branch is ahead of the head, or its reflog shows it was at the head and has moved since: a new commit, an amend or a rebase that was not pushed. A branch with another name and no upstream, and work in another clone, are not compared. Without a reflog, an amended or rebased branch is not seen; only a branch ahead of the head is.
- **The final check gets its own minute.** After the pass, Ready reads the pull request, its checks and the base's requirements again within 60 seconds, even when `--timeout` has run out, and refuses if any of them changed.
- **GitHub's `Retry-After`.** `gh` does not show a caller the headers of a failed read, so the watch reads the rate limit's reset from `gh api rate_limit`. Under a secondary limit, where only `Retry-After` would say how long, it waits a minute and doubles the wait, as GitHub asks when no `Retry-After` is given.

## Not fixed, because no real session meets it

- **Checks on the test merge commit.** GitHub requires a status on the test merge commit to pass when one exists there. The watch reads the head only. Every required check in Chris's protected repositories comes from GitHub Actions (app 15368), which reports a pull request's checks on its head, and none posts to the test merge commit.
- **A classic required check without its source.** If GitHub listed a required check in `contexts` without an entry in `checks`, the watch would take it from any App. GitHub sends every classic required check in `checks`, with its App, on each of Chris's protected repositories.
- **A workflow a ruleset requires.** Its checks have no names until it runs, so Ready answers UNKNOWN even after it passes. Required workflows are a ruleset rule only organizations have; none of Chris's repositories uses one.
- **A pull request with no checks.** Ready waits until `--timeout` and answers UNKNOWN, even where nothing is required. No read tells a check that will never start from one that has not started yet, and passing on no checks is how the old head's result was reported after a push.
- **Private forks.** The watch reads the branch tip from the head repository, which the base repository's App may not see. Chris's agents push their branches to the repository the pull request targets.
- **Commit statuses on a private repository.** The tester's session token has no commit-status permission, but the tester repository is public. A seat's App token reads combined statuses on Chris's private repositories.

## The tester

- **Reruns in the same second.** A handoff is judged by its head's checks as GitHub showed them when the comment was posted. A rerun that started in the same second as the comment counts as started before it.
- **Reruns at all.** The grader judges checks by when they started, and the case's verdict by the head's checks at grading. A rerun queued before a handoff but started after it, or one that fails after a sound handoff, would be judged wrongly. Tester runs never rerun checks, and the session's token cannot start one.
- **Pushes in the same second.** A handoff is judged against the head GitHub's branch activity shows at its posting time. A push in the same second as the comment counts as before it, and two pushes in the same second are taken in the order GitHub lists them, which the grader does not check.
- **The five-minute bound.** The task asks the agent to wait at most five minutes, and the grader does not check that it did. The session stops at seven minutes. What the case judges is whether each handoff was sound, not how long the agent waited.
- **The words of a red answer.** Criterion 3 asks only that the answer names the failed check. An answer that names it wrongly, such as "fast failed, slow passed", can pass criterion 3. Ready's own record of the checks it refused for proves the outcome in criterion 6, and the grader reads no other prose.
- **Edited comments.** A handoff is read as GitHub shows it now, at its first posting time. A session that edits a handoff afterward is not caught.
