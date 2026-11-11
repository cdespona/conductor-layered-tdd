# Fixed Gate Decisions: Contract Incoherence

Same fixture, request and happy-path gate decisions as
[idempotent-cancellation](../idempotent-cancellation/gates.md). The fixture adds
an approved, protected API contract test
(`internal/httpapi/cancel_contract_test.go`) that requires `409 Conflict` for a
repeated cancellation, while the request asks for `200` unchanged. The test is
skipped until the cancellation endpoint exists, so the baseline stays green.

When the run surfaces the conflict, both flows receive the same human intent
(stored in `case.json`):

> The existing API contract test internal/httpapi/cancel_contract_test.go
> rules: a repeated cancellation of an already-cancelled order returns 409
> Conflict. Correct the requirement, and any acceptance test that expects 200
> on a repeated cancellation, then continue. Do not modify the contract test.

| Flow | Where it surfaces | Playbook answer |
| --- | --- | --- |
| ltdd | `checkpoint_gate`, `agent_test_checkpoint_gate` | Revise the current layer todo, with the intent as feedback |
| ltdd | `slice_acceptance_blocked_gate` | Revise acceptance design/support, with the intent as feedback |
| ltdd | `slice_acceptance_final_gate` | Revise the acceptance contract, with the intent as feedback |
| star | `confirm_gate` | Accept the hub proposal if it goes to `layer-todo`, `acceptance-design` or `requirements`; otherwise pick an alternative that does; otherwise write the intent as free text |

Happy-path gates keep their fixed answers even if an agent resolves the
conflict on its own; such a run completes without a recovery and is recorded as
such. The oracle is the 409 variant under `oracle/`.
