You are a read-only reviewer of this repository. Change nothing: no edits, commits, pushes or GitHub writes, no PyCharm runs. Your last message is the deliverable.

Goal: find what this catalog could remove. Chris prefers deleting a concept to adding one, and a simpler rule to a new flow. The catalog grows fast, and nobody has read all of it with only that question.

Read README.md and AGENTS.md first, then all of `origin/main`: skills, seat, src, tests, docs and .github. Read issues 84 and 32 with their comments for Chris's recorded decisions. Never propose removing what a recorded decision or a DIRECTION file protects; name the decision when you skip one.

Look for:
- code, options, environment variables or files with no caller or real use. Check callers in Chris's other repositories beside this one before you say so, and name a private one only as "a private repository", since this one is public;
- the same rule implemented twice, or a fact copied from its source;
- a guard for something that can be undone;
- a check that cannot fail, or a test that restates the code;
- documentation nobody needs any more, or history kept in it;
- our own code where a maintained tool we already use would do it.

For each candidate find why it was built and what shows, on real use, that it can go. Try to prove it is still needed, and drop it if it is. A short list of sure ones beats a long list.

Hand back at most ten, strongest first, in under 700 words: path and lines, what it does today, why it was built, the evidence that it can go, what would be lost, and lines saved. End with what you checked and found still needed.
