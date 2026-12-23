# 2026-12-23 Star vs Linear

## Status

**The star does not meet all the success criteria.** Both flows cost about the
same. The star completed 2 of 3 incoherence runs, but its median recovery cost
is higher than linear's by the metric used for this benchmark, and equal within
noise when both flows are measured from the same point. Linear completed all 6
of its runs; the star completed 4 of 6.

**The criteria miss a difference that favours the star.** "Completed" only means
that the workflow reached its end. Two linear runs did so although their own
final review said the slice was not ready, and linear never corrected the
requirement that the human had overruled. See "What the criteria do not
measure". Those checks were added after seeing the results, so they do not
change the verdict above.

| Criterion | Result | Met |
| --- | --- | --- |
| Incoherence: star completes at least 2 of 3 with a green oracle | 2 of 3 | yes |
| Incoherence: lower median recovery cost than linear | $1.054 vs $0.845 (+25%) | **no** |
| Normal: median total cost at most 10% above linear | $2.47 vs $2.48 (-0.4%) | yes |
| Oracle and boundaries green in every completed run | 10 of 10 | yes |

One star stop is a workflow bug, fixed in #19. The other was caused by the
benchmark runner, so that run says nothing about whether the star would have
finished.

## Runs

Three full runs per flow and case, `budget_usd: 5` enforced, noisy suite,
Graphify off, gates answered by `run-fixed-playbook.py`.

| Case | Flow | Run | Cost USD | Calls | Layers approved | End | Oracle / boundary |
| --- | --- | --- | ---: | ---: | ---: | --- | --- |
| Normal | linear | 1 | 2.33 | 18 | 3 | completed | pass / pass |
| Normal | linear | 2 | 2.609 | 22 | 3 | completed | pass / pass |
| Normal | linear | 3 | 2.479 | 20 | 3 | completed | pass / pass |
| Normal | star | 1 | 2.47 | 18 | 3 | completed | pass / pass |
| Normal | star | 2 | 2.388 | 18 | 3 | completed | pass / pass |
| Normal | star | 3 | 3.566 | 35 | 3, then L30 again | **stopped** (runner) | pass / pass |
| Incoherence | linear | 1 | 2.75 | 20 | 3 | completed | pass / pass |
| Incoherence | linear | 2 | 2.453 | 19 | 3 | completed | pass / pass |
| Incoherence | linear | 3 | 2.484 | 19 | 3 | completed | pass / pass |
| Incoherence | star | 1 | 2.556 | 21 | 3 | completed | pass / pass |
| Incoherence | star | 2 | 2.516 | 21 | 3 | completed | pass / pass |
| Incoherence | star | 3 | 1.058 | 14 | 0 | **stopped** (workflow) | fail / pass |

The normal-case star median is $2.47 whether run 3 counts at its real cost or
as unbounded.

Neither star stop decides a cost criterion. Whatever run 3 had cost, the star's
median recovery cost would stay at $1.05 and its normal-case median between
$2.39 and $2.47, under the $2.73 limit.

## What the criteria do not measure

Checked afterwards on the nine runs whose files survive.

| Check | Linear | Star |
| --- | --- | --- |
| Finished runs whose final review said "ready to finish" | 2 of 4 | 3 of 3 |
| Action after a final review said "not ready" | finished anyway (2 of 2) | reopened L30 and fixed it (1 of 1), then stopped by the runner |
| Incoherence: requirements file corrected after the human ruling | 0 of 2 | 3 of 3 |
| Finished runs where GET answers 409 instead of 500 to `ErrCannotCancel` | 2 of 4 | 2 of 3 |

- **Going back.** After linear's final review the human can only capture memory,
  finish, or redo the review. No option returns to a layer. The star can reopen
  one, which is the capability it was built for.
- **Correcting the source.** The human intent was "correct the requirement and
  continue". Linear applied the ruling to the acceptance design and left the
  requirements unresolved; both of its final reviews list that as a residual
  risk. The star rewrote the requirements every time.
- **Not better at finding defects.** The last row comes from a probe run on the
  delivered code. Both flows shipped that GET change unnoticed in some runs, and
  the oracle does not test it. It is latent: the real service never returns that
  error from `Get`.
- **The playbook inflates the first two rows.** It approves every layer, even
  when the layer review recommends against it. A human who read that
  recommendation in linear could have asked for fixes at the layer gate, before
  the final review. The same applies to star normal run 3.

## Recovery cost in the incoherence case

| Measured from | Linear | Star |
| --- | --- | --- |
| Last agent before the first recovery gate (`recovery-cost.py`) | 1.050, 0.784, 0.845 | 1.055, 1.053, not recovered |
| Requirements griller, which reports the conflict in both flows | not available, 0.999, 1.061 | 1.055, 1.053, not recovered |

`recovery-cost.py` starts later in linear. There the griller reports the
conflict in its summary, the playbook approves the requirements, and the flow
only stops after the first acceptance design. The star stops at the griller. The
second row removes that difference, and the flows are then within about 1%.
Both windows end at the first approved layer, so they mostly contain normal L10
work. The seeded conflict surfaces at requirements, not at L30 as the case was
designed to do, so this benchmark never tested a late incoherence.

## Why two star runs stopped

**Incoherence, run 3: workflow bug.** The planner wrote `design_decisions` as a
list. `slice-acceptance.py` accepts only a string and reports anything else as
`missing acceptance design field: design_decisions`. The hub relayed "missing"
three times, the planner kept the list, and the run reached the cap of 5
escalations. Linear shares the check and could have hit it too. #19 accepts
lists and names the real problem. The run was not repeated with that fix.

**Normal, run 3: runner bug.** The final reviewer found that L30 had changed the
GET error response. The layer review had already rejected L30 for that, but the
playbook approved it regardless. The star reopened L30, fixed it and got it re-approved for $0.48. The runner then
answered "more layers" when none remained, L30 was selected again, and no new
red test was possible. It also labelled the stopped run `completed`, because
Conductor exits 0 for a stop. Both runner errors are fixed and tested. The run
is counted here as not completed.

## What would settle it

A case whose incoherence only surfaces at L30 or at the final review, with a
playbook that acts on a negative review and a "completed" that requires the
final review to be ready. That tests the star's purpose; this benchmark mostly
did not.

## Limits

- Three runs per cell. Differences of a few percent are noise.
- The human's answer was readable inside the project. `materialize` copied
  `gates.md` and the case metadata into `.benchmark/`, and in three of the five
  incoherence runs with surviving logs the acceptance planner opened them:
  linear run 3 before the human had answered, star runs 2 and 3 only afterwards.
  The requirements griller, which reports the conflict first, never did.
- The runs span several versions. Linear run 1 of both cases predates the
  layer-todo naming fix (#17), and the ruling fix (#18) came after star run 1 of
  the normal case. Run 1 of three cells used Conductor 0.1.44; the rest used
  0.1.45.
- Star run 1 of each case is the first that completed after fixes. Earlier star
  attempts failed on defects fixed in #16, #17 and #18 or on runner errors. An
  earlier linear round also failed, on the scope check fixed in #16.
- The raw logs of run 1 were lost for three cells (all but incoherence star), so
  those rows come from the summaries taken when they finished.
