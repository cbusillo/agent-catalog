# Ready: known limits

What the checks watch's [`ready.py`](../skills/checks-watch/SKILL.md) and the tester's `ready` case do not guard, and why.

## The script

- **Another actor in the same seconds.** Ready reads the pull request again just before it posts and refuses if the head, base, state, draft flag or conflict changed. A push or retarget in the second between that read and the post is not seen. The comment names the full SHA, and the merge is made with `gh pr merge --match-head-commit SHA`, so GitHub refuses to merge any other head.
- **A local check, not a guard.** Ready refuses when this checkout holds commits on top of the head. A checkout that never fetched the head, or works on another branch, is not compared.

## The tester

- **Reruns in the same second.** A handoff is judged by its head's checks as GitHub showed them when the comment was posted. A rerun that started in the same second as the comment counts as started before it.
- **Edited comments.** A handoff is read as GitHub shows it now, at its first posting time. A session that edits a handoff afterward is not caught.
