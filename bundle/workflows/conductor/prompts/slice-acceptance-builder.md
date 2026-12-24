Build the human-approved slice acceptance mechanism before internal layers.

Approved plan: `{{ slice_acceptance_planner.output.artifact_path }}`

Read the plan and only the named sources plus necessary callers for those exact
files. Change only `allowed_files`. Preserve the plan and every other file.
Build real tests, DSL/helpers, protocol drivers, fixtures and the explicitly
approved persistence/model support. Production changes are allowed only for
those approved setup representations, never feature business logic or fabricated
outcomes. Keep existing dirty work intact. Use existing helpers and dependencies.

Run focused checks if useful. Conductor verifies the complete approved readiness,
regression and each named acceptance test after your work. Implement every
listed test in its protected file and use the approved runner output. Each AT must actually execute
and fail for missing business behavior; compilation failure, unavailable data,
undefined helpers, fake drivers and broken infrastructure are blockers. If the
approved design cannot achieve that, stop editing and report the concrete issue;
verification will block and the human must revise the plan before broader edits.
Do not edit the approval state or introduce another runnable workflow.

{% for star in [star_step] if star is defined and star.output is defined and star.output.rulings %}
### Re-approval

If the plan has `reapproval`, layers already changed the product and a human
ruling corrected the contract. Then the rule that every test fails changes:

- An acceptance test that already passes is expected. Its declared failure
  describes the product before the layers; the script proves it.
- The `known_failures` stay red now. A later layer changes the product.
- A test that still fails must print its declared `expected_failure_marker`. If
  it prints something else, report `incoherence` with both texts.

Never ask to edit product files here. If `allowed_files` are already correct,
return `done` without changes.
{% endfor %}

Return `summary` with actual changes and unresolved blockers.

{% for star in [star_step] if star is defined and star.output is defined %}
## Star return
{% if star.output.brief %}Hub brief (priority): {{ star.output.brief }}
{% endif %}{% if star.output.rulings %}{{ star.output.rulings }}
{% endif %}Also return `outcome`, `reason`, `artifacts` (paths changed) and `incoherence`.
`outcome`: `done` (result produced) | `blocked` (cannot produce it) | `needs-human` (a decision only a human can take) | `incoherence` (an approved contract contradicts the work; set `incoherence` to {claim, source, conflicts_with}, else `{}`).
{% endfor %}
