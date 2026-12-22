# Write the next disk evaluation

Start with `CASES` in [disk.py](disk.py). Each entry gives free space in GiB
at one-minute intervals, inventory rows in bytes, snapshot age in seconds,
and the actions you expect in the first three recommendations.

- **cache-boundary** holds free space at 15 GiB for six samples. The first
  sample starts the clock. Five minutes later, a complete Swift cache of
  exactly 1 GiB qualifies for inspection. Missing categories still matter.
- **partial-cache** puts a 40 GiB incomplete measurement next to a 2 GiB
  completed one. The size of an incomplete row cannot justify a recommendation.
  The critical reading also makes the order of the first action important.

There are eighteen disk scenarios and two growth scenarios. The disk cases
sit on either side of each limit, such as size, age, coverage, free space and
recent loss. To add another, try one at a time.

1. Pick one decision boundary that no case covers. Give the case a name that
   says which side of the limit it tests.
2. Predict the allowed actions before looking at `evidence.options`. A missing
   measurement is unknown, while a measured zero counts as coverage.
3. If the case should rule an action out, fill all three expected slots or end
   with `compare_history`. Recall ignores extra actions, so a wrong one is
   caught only when it pushes an expected action out of the first three.
4. Run `make eval`. If the label is rejected, inspect the incident trigger
   and coverage before changing it. Keep real machine data out of fixtures.

## What blocks a change

Offline checks require full recall@3 for new cases. The critical size-only
ranking has a floor of two out of three. For the growth pair, the size-only
regrowth control must retain two out of three and the other arms must retain
both a correct first inspection and full recall. These are rules scores.

CI compares the two investigation source files against the first parent of
the tested merge or squash commit. Any change to `hangar/evidence.py` or
`hangar/luna.py` requires comparable measurements, even a refactor. The
manual release runs the same checks. No CI job signs in to Luna.

Only with explicit approval, run `uv run --locked python -m evals.model_gate --live`
locally. This uses the existing isolation and included-usage checks and makes
up to five live calls, one critical replay and two paired growth trials.
Review the aggregate scores and metadata in `evals/results/luna.json` before
committing. Git retains earlier versions. The report contains no responses.

First land a baseline from the unchanged model and prompt in its own PR.
Then measure the candidate with the same fixtures. Each metric must match
or improve on the protected base. If the trial files change, remeasure the
unchanged model separately before changing it. Git review establishes the
origin of these measurements. The comparison cannot authenticate a hand-edited score.
