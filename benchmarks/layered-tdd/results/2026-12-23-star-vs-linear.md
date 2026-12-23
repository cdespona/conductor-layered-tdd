# 2026-12-23 Star vs Linear

## Status

**The star does not meet all the success criteria.** Both flows cost about the
same. The star completed 2 of 3 incoherence runs, but its median recovery cost
is higher than linear's by the metric used for this benchmark, and equal within
noise when both flows are measured from the same point. Linear completed all 6
of its runs; the star completed 4 of 6.

| Criterion | Result | Met |
| --- | --- | --- |
| Incoherence: star completes at least 2 of 3 with a green oracle | 2 of 3 | yes |
| Incoherence: lower median recovery cost than linear | $1.054 vs $0.845 (+25%) | **no** |
| Normal: median total cost at most 10% above linear | $2.47 vs $2.48 (-0.4%) | yes |
| Oracle and boundaries green in every completed run | 10 of 10 | yes |

One star stop is a workflow bug with a clear fix. The other was caused by the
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
escalations. Linear shares the check and could hit it too. The fix is to name
the wrong type in the message, or to accept a list of strings.

**Normal, run 3: runner bug.** The final reviewer found that L30 had changed the
GET error response, a real regression that the layer review had let through. The
star reopened L30, fixed it and got it re-approved for $0.48. The runner then
answered "more layers" when none remained, L30 was selected again, and no new
red test was possible. It also labelled the stopped run `completed`, because
Conductor exits 0 for a stop. Both runner errors are fixed and tested. The run
is counted here as not completed.

## Limits

- Three runs per cell. Differences of a few percent are noise.
- The runs span several versions. Linear run 1 of both cases predates the
  layer-todo naming fix (#17), and the ruling fix (#18) came after star run 1 of
  the normal case. Run 1 of three cells used Conductor 0.1.44; the rest used
  0.1.45.
- Star run 1 of each case is the first that completed after fixes. Earlier star
  attempts failed on defects fixed in #16, #17 and #18 or on runner errors. An
  earlier linear round also failed, on the scope check fixed in #16.
- The raw logs of run 1 were lost for three cells (all but incoherence star), so
  those rows come from the summaries taken when they finished.
