---
name: inspect
description: Inspect changed code with this catalog's `inspect-python` and read its answer. Use after the last edit to Python or Odoo code and before you hand it back, push it or call it done, and when someone asks for an inspection or about IDE warnings.
---

**When.** After your last edit to code, before you hand back. An edit after it needs a new run. A change to text alone needs none.

**Command.** Run the one the repository names, in its `AGENTS.md`, `scripts/inspect` or `qualityGate.inspection` in `.github/github.json`. If that is a bare `inspect-python`, or there is none, run it in the worktree you changed as:

```sh
uvx --from "git+https://github.com/cbusillo/agent-catalog" inspect-python --changed
```

**The answer.**

- `clean` (exit 0) covers only the files it names.
- Findings (exit 1): fix each one in every file you changed, also on lines you did not change (Chris, December 4, 2026). Leave other files alone. Fix the cause; silence only a proven false alarm, on its one line, and say so.
- `UNKNOWN` (exit 2) is no answer, never a pass. Fix the reason it gives and run it again, or hand back with that reason.

More: [docs/python-inspection.md](../../docs/python-inspection.md).
