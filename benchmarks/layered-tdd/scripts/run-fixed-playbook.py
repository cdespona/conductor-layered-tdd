#!/usr/bin/env python3
"""Run the fixed layered-TDD benchmark playbook for the linear or star flow.

Every human gate is answered from a fixed table keyed by gate name, so runs
are repeatable without anyone at the keyboard. Recovery gates (checkpoints,
blocked acceptance, the star confirmation gate) are answered by the case's
recorded human *intent* rather than by a fixed option, so both flows receive
the same instruction wherever their route surfaces the problem. Any gate the
table does not know stops the run and records it as non-comparable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import pexpect


TIMEOUT_SECONDS = 1800
FULL_LAYERS = ("L10-domain", "L20-service", "L30-http")
MAX_GATES = 60
MAX_SAME_GATE = 8
# Every pattern runs on clean text: Terminal strips ANSI styling before
# matching, because Conductor styles parts of one sentence separately.
ANSI_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]|\r")
MULTILINE_PROMPT = r"Finish with '\.' on its own line"
GATE_HEADER = r"Agent: (?P<gate>\w+_gate)\s"
OPTION_PROMPT = r"Select option[^:]*: "
EOF = object()
# A prompt waiting for input with no output for this long is one the runner
# did not recognise: stop at once instead of waiting for TIMEOUT_SECONDS.
STALL_SECONDS = 90
PROMPT_TAIL = re.compile(
    r"(Select option[^\n]*|Please provide[^\n]*|Enter your answer[^\n]*|Ctrl-D[^\n]*|"
    r"[^\n]*\?\s*|[^\n]*:\s*)$"
)
OPTION_LINE = re.compile(r"\[(?P<number>\d+)\]\s+(?P<label>[^\r\n]+)")
DEFAULT_INTENT = (
    "Keep the approved request contract and fix the reported problem inside the "
    "current spoke or layer, then continue."
)
# Gates that only appear when the route left the happy path. Their answers use
# the case intent; any run that reaches one is flagged as a recovery run.
RECOVERY_GATES = {
    "checkpoint_gate",
    "agent_test_checkpoint_gate",
    "slice_acceptance_blocked_gate",
    "slice_acceptance_final_gate",
    "test_author_preparation_gate",
    "test_author_result_gate",
    "layer_context_failure_gate",
    "layer_todo_naming_gate",
    "confirm_gate",
}


class UnrecognisedPromptError(RuntimeError):
    def __init__(self, waiting_for: list[str], tail: str) -> None:
        super().__init__(f"unrecognised prompt while waiting for {waiting_for}")
        self.waiting_for = waiting_for
        self.tail = tail


def strip_ansi(text: str) -> str:
    return ANSI_SEQUENCE.sub("", text)


class Terminal:
    """Match Conductor prompts against ANSI-free text and send answers."""

    def __init__(self, child, timeout: float = TIMEOUT_SECONDS, stall: float = STALL_SECONDS) -> None:
        self.child = child
        self.timeout = timeout
        self.stall = stall
        self.raw = ""
        self.buffer = ""
        self.before = ""
        self.match: re.Match[str] | None = None

    def feed(self, chunk: str) -> None:
        self.raw += chunk
        # Keep an escape sequence split across reads until it is complete.
        cut = self.raw.rfind("\x1b")
        if cut >= 0 and not ANSI_SEQUENCE.match(self.raw, cut):
            ready, self.raw = self.raw[:cut], self.raw[cut:]
        else:
            ready, self.raw = self.raw, ""
        self.buffer += strip_ansi(ready)

    def search(self, patterns: list[object]) -> int | None:
        found = None
        for index, pattern in enumerate(patterns):
            if pattern is EOF:
                continue
            match = re.search(pattern, self.buffer)
            if match and (found is None or match.start() < found[1].start()):
                found = (index, match)
        if found is None:
            return None
        index, match = found
        self.before, self.match = self.buffer[:match.start()], match
        self.buffer = self.buffer[match.end():]
        return index

    def read(self) -> str:
        return self.child.read_nonblocking(65536, timeout=1)

    def expect(self, patterns: list[object]) -> int:
        started = last_output = time.monotonic()
        while True:
            index = self.search(patterns)
            if index is not None:
                return index
            try:
                chunk = self.read()
            except pexpect.TIMEOUT:
                now = time.monotonic()
                if now - started > self.timeout:
                    raise
                tail = self.buffer[-400:]
                if now - last_output > self.stall and PROMPT_TAIL.search(tail.rstrip(" ") or "x"):
                    raise UnrecognisedPromptError([str(p) for p in patterns if p is not EOF], tail)
                continue
            except pexpect.EOF:
                if EOF in patterns:
                    self.before, self.match = self.buffer, None
                    self.buffer = ""
                    return patterns.index(EOF)
                raise
            last_output = time.monotonic()
            self.feed(chunk)

    def sendline(self, text: str) -> None:
        self.child.sendline(text)


class UnexpectedGateError(RuntimeError):
    def __init__(self, expected_gate: str, unexpected_gate: str) -> None:
        self.expected_gate = expected_gate
        self.unexpected_gate = unexpected_gate
        super().__init__(f"unexpected gate before {expected_gate}: {unexpected_gate}")


@dataclass
class Answer:
    option: int
    field: str = ""
    value: str = ""


@dataclass
class PlaybookState:
    flow: str
    run_kind: str
    run_layers: tuple[str, ...]
    graphify: bool = False
    intent: str = DEFAULT_INTENT
    intent_targets: tuple[str, ...] = ()
    # Regexes for a hub brief that contradicts the intent: a human would not
    # accept such a proposal, so the runner restates the intent instead.
    intent_rejects: tuple[str, ...] = ()
    approved_layers: int = 0
    intent_given: bool = False
    gates: list[str] = field(default_factory=list)
    recovery: list[dict[str, object]] = field(default_factory=list)


def benchmark_scope(case: dict[str, object]) -> tuple[str, tuple[str, ...]]:
    run_kind = str(case.get("run_kind", "full"))
    raw_layers = case.get("run_layers", FULL_LAYERS)
    if not isinstance(raw_layers, (list, tuple)) or not all(
        isinstance(layer, str) for layer in raw_layers
    ):
        raise ValueError("run_layers must be an array of layer identifiers")
    run_layers = tuple(raw_layers)
    if run_kind not in {"full", "one-layer-diagnostic"}:
        raise ValueError(f"unsupported benchmark run_kind: {run_kind}")
    if run_kind == "full" and run_layers != FULL_LAYERS:
        raise ValueError(f"full benchmark must run layers in order: {FULL_LAYERS}")
    if run_kind == "one-layer-diagnostic" and run_layers != ("L10-domain",):
        raise ValueError("one-layer diagnostic currently supports only L10-domain")
    return run_kind, run_layers


def layer_approval_response(
    run_kind: str, index: int, layer_count: int, flow: str = "linear"
) -> tuple[int, str]:
    if run_kind == "one-layer-diagnostic":
        # "Stop this slice": option 4 in ltdd, 5 in the star (after Redirect).
        return (5 if flow == "star" else 4), ""
    # A layer re-approved after the last one (the star reopened it from the
    # final review) leaves no layer to select either: go to the final review.
    return (2 if index >= layer_count - 1 else 1), "feedback"


def parse_options(text: str) -> list[tuple[int, str]]:
    return [
        (int(match.group("number")), match.group("label").strip())
        for match in OPTION_LINE.finditer(text)
    ]


def proposal_brief(text: str) -> str:
    """The hub's brief from the rendered confirmation box, unwrapped."""
    flat = re.sub(r"\s+", " ", re.sub(r"[│╭╮╰╯─]", " ", text))
    match = re.search(r"Brief for [\w-]+: (.*?)(?: Consequences:| Or write something else|$)", flat)
    return match.group(1).strip() if match else ""


def contradicts_intent(text: str, state: PlaybookState) -> bool:
    return any(re.search(pattern, text) for pattern in state.intent_rejects)


def confirm_answer(options: list[tuple[int, str]], state: PlaybookState, text: str = "") -> Answer:
    """Answer the star confirmation gate by intent.

    Normal case (no intent targets): accept the hub proposal, else the first
    recovery choice. Intent case: the human's decision has to reach the hub, as
    ltdd passes it in the gate feedback, so the first confirmation writes the
    intent as free text. Once given, accept only a hub proposal or alternative
    (both carry a brief) that goes to an intent target; plain retries carry no
    decision and are never chosen. A proposal whose brief contradicts the
    intent is never accepted: the intent is restated as free text instead.
    At the escalation cap, stop.
    """
    def target(label: str) -> str:
        return label.split(":", 1)[1].split("—", 1)[0].strip() if ":" in label else ""

    labels = dict(options)
    if any(label.startswith("Continue (+") for label in labels.values()):
        return Answer(next(n for n, l in options if l.startswith("Stop")))
    accepts = [(n, l) for n, l in options if l.startswith("Accept:")]
    alternatives = [(n, l) for n, l in options if l.startswith("Alternative:")]
    recovery = [
        (n, l) for n, l in options
        if l.startswith(("Retry:", "Continue:", "Review in the spoke gate:"))
    ]
    free_text = next((n for n, l in options if "Write your own" in l), None)
    if not state.intent_targets:
        if accepts:
            return Answer(accepts[0][0])
        if recovery:
            return Answer(recovery[0][0])
    else:
        if state.intent_given:
            brief = proposal_brief(text)
            for number, label in accepts + alternatives:
                carried = brief if label.startswith("Accept:") else label
                if target(label) in state.intent_targets and not contradicts_intent(carried, state):
                    return Answer(number)
        if free_text is not None:
            state.intent_given = True
            return Answer(free_text, "answer", state.intent)
    raise UnexpectedGateError("an intent-compatible confirmation choice", "confirm_gate")


def decide(gate: str, options: list[tuple[int, str]], state: PlaybookState, text: str = "") -> Answer:
    """Return the fixed playbook answer for one gate presentation."""
    star = state.flow == "star"
    happy = {
        "graphify_update_gate": Answer(2 if state.graphify else 3),
        "requirements_gate": Answer(1, "feedback"),
        "requirements_revision_gate": Answer(1, "feedback"),
        "slice_requirements_gate": Answer(1, "feedback"),
        "slice_requirements_revision_gate": Answer(1, "feedback"),
        "slice_acceptance_design_gate": Answer(1),
        "slice_acceptance_validation_gate": Answer(1),
        "layer_todo_gate": Answer(1, "feedback"),
        "layer_todo_revision_gate": Answer(1, "feedback"),
        "red_suite_evidence_gate": Answer(1, "feedback"),
        "memory_gate": Answer(2, "feedback"),
    }
    if star:
        happy["layer_map_gate"] = Answer(1, "feedback")
        happy["layer_map_revision_gate"] = Answer(1, "feedback")
    if gate in happy:
        return happy[gate]

    layer_index = min(state.approved_layers, len(state.run_layers) - 1)
    if gate == "layer_selection_gate" or (gate == "layer_map_revision_gate" and not star):
        return Answer(1, "selected_layer", state.run_layers[layer_index])
    if gate == "layer_approval_gate":
        option, answer_field = layer_approval_response(
            state.run_kind, state.approved_layers, len(state.run_layers), state.flow
        )
        return Answer(option, answer_field)

    recovery = {
        "checkpoint_gate": Answer(1, "feedback", state.intent),
        "agent_test_checkpoint_gate": Answer(1, "feedback", state.intent),
        "slice_acceptance_blocked_gate": Answer(1, "feedback", state.intent),
        "slice_acceptance_final_gate": Answer(2, "feedback", state.intent),
        "test_author_preparation_gate": Answer(1, "feedback", state.intent),
        "test_author_result_gate": Answer(1, "feedback", state.intent),
        "layer_context_failure_gate": Answer(1, "feedback", state.intent),
        "layer_todo_naming_gate": Answer(1, "feedback", state.intent),
    }
    if gate in recovery:
        return recovery[gate]
    if gate == "confirm_gate" and star:
        return confirm_answer(options, state, text)
    raise UnexpectedGateError("a known playbook gate", gate)


def preserve_event_log(
    run_id: str,
    destination: Path,
    conductor_log_dir: Path | None = None,
) -> Path | None:
    log_dir = conductor_log_dir or (Path(tempfile.gettempdir()) / "conductor")
    event_candidates = sorted(log_dir.glob(f"conductor-layered-*-{run_id}.events.jsonl"))
    if not event_candidates:
        return None
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(event_candidates[-1], destination)
    return destination


def non_comparable_outcome(
    error: UnexpectedGateError,
    run_kind: str,
    run_layers: tuple[str, ...],
) -> dict[str, object]:
    return {
        "status": "non-comparable",
        "claim_eligible": False,
        "reason": "unexpected-human-gate",
        "unexpected_gate": error.unexpected_gate,
        "expected_gate": error.expected_gate,
        "run_kind": run_kind,
        "run_layers": list(run_layers),
    }


def write_outcome(path: Path, outcome: dict[str, object]) -> None:
    path.write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")


def field_prompts(field: str) -> list[str]:
    # Single-line fields prompt "  <field>: "; multiline ones (the star
    # free-text answer) ask to finish with a lone "." line instead.
    return [MULTILINE_PROMPT, r"(?m)^\s*" + re.escape(field) + r": "]


def answer_gate(terminal: Terminal, answer: Answer) -> None:
    terminal.sendline(str(answer.option))
    if answer.field:
        multiline = terminal.expect(field_prompts(answer.field))
        terminal.sendline(answer.value)
        if multiline == 0:
            terminal.sendline(".")


def drive(terminal: Terminal, state: PlaybookState) -> None:
    while True:
        index = terminal.expect([GATE_HEADER, EOF])
        if index == 1:
            return
        gate = terminal.match.group("gate")
        state.gates.append(gate)
        if len(state.gates) > MAX_GATES or state.gates.count(gate) > MAX_SAME_GATE:
            raise UnexpectedGateError("a bounded gate route", gate)
        terminal.expect([OPTION_PROMPT])
        options = parse_options(terminal.before)
        answer = decide(gate, options, state, terminal.before)
        if gate in RECOVERY_GATES:
            label = next((l for n, l in options if n == answer.option), "")
            state.recovery.append(
                {"gate": gate, "option": answer.option, "label": label,
                 "free_text": bool(answer.field == "answer"), "at": time.time()}
            )
        answer_gate(terminal, answer)
        if gate == "layer_approval_gate" and answer.option in (1, 2):
            state.approved_layers += 1


def terminal_step(events_log: Path | None) -> str:
    """Terminal step the workflow reached: Conductor exits 0 for ``stopped`` too."""
    if events_log is None or not events_log.is_file():
        return ""
    last = ""
    for line in events_log.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            name = (event.get("data") or {}).get("agent_name")
            if event.get("type") == "agent_started" and name in {"done", "stopped", "failed"}:
                last = name
    return last


def run_status(run_kind: str, exit_status: int | None, approved: int, expected: int, terminal: str) -> str:
    if exit_status != 0:
        return "stopped"
    if run_kind != "full":
        return "completed"
    return "completed" if approved >= expected and terminal == "done" else "stopped"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the fixed layered-TDD benchmark playbook.")
    parser.add_argument("project", type=Path)
    parser.add_argument("--run-log", required=True, type=Path)
    parser.add_argument("--flow", choices=("linear", "star"), default=None)
    args = parser.parse_args()

    project = args.project.resolve()
    run_log = args.run_log.resolve()
    try:
        run_log.relative_to(project)
    except ValueError:
        pass
    else:
        parser.error("--run-log must be outside the benchmark project")

    request = (project / ".benchmark" / "request.md").read_text(encoding="utf-8")
    case = json.loads((project / ".benchmark" / "case.json").read_text(encoding="utf-8"))
    try:
        run_kind, run_layers = benchmark_scope(case)
    except ValueError as error:
        parser.error(str(error))
    flow = args.flow or str(case.get("flow", "linear"))
    state = PlaybookState(
        flow=flow,
        run_kind=run_kind,
        run_layers=run_layers,
        graphify=bool(case.get("graphify")),
        intent=str(case.get("intent") or DEFAULT_INTENT),
        intent_targets=tuple(case.get("intent_targets") or ()),
        intent_rejects=tuple(case.get("intent_rejects") or ()),
    )
    run_log.parent.mkdir(parents=True, exist_ok=True)
    debug_log = run_log.with_name(f"{run_log.name}.conductor-debug.log")
    events_log = Path(f"{run_log}.events.jsonl")
    outcome_log = Path(f"{run_log}.outcome.json")
    run_id = secrets.token_hex(8)
    workflow = "layered-star.yaml" if flow == "star" else "layered-tdd.yaml"

    command = [
        "run",
        f"workflows/conductor/{workflow}",
        "--workspace-instructions",
        "--log-file",
        str(debug_log),
        "--input",
        f"task_slug=benchmark-{case.get('case', 'idempotent-cancellation')}",
        "--input",
        f"test_command={case['test_command']}",
        "--input",
        "lint_command=make lint",
        "--input",
        "security_command=make audit",
        "--input",
        f"request={request}",
    ]

    environment = os.environ.copy()
    environment.setdefault("NO_COLOR", "1")
    environment["CONDUCTOR_RUN_ID"] = run_id
    started = time.time()
    outcome: dict[str, object] = {"flow": flow, "run_kind": run_kind, "run_layers": list(run_layers)}
    with run_log.open("w", encoding="utf-8") as log:
        child = pexpect.spawn(
            "conductor", command, cwd=str(project), env=environment,
            encoding="utf-8", timeout=TIMEOUT_SECONDS,
        )
        child.logfile_read = log
        try:
            drive(Terminal(child), state)
            child.close()
            exit_status = child.exitstatus
        except UnexpectedGateError as error:
            outcome.update(non_comparable_outcome(error, run_kind, run_layers))
            child.close(force=True)
            exit_status = None
        except UnrecognisedPromptError as error:
            outcome.update(status="unrecognised_prompt", claim_eligible=False,
                           waiting_for=error.waiting_for, prompt_tail=error.tail)
            child.close(force=True)
            exit_status = None
        except pexpect.TIMEOUT:
            outcome.update(status="timeout", claim_eligible=False)
            child.close(force=True)
            exit_status = None

    outcome["exit_status"] = exit_status
    outcome.update(
        gates=state.gates,
        human_gates=len(state.gates),
        approved_layers=state.approved_layers,
        recovery=state.recovery,
        recovered=bool(state.recovery),
        elapsed_seconds=round(time.time() - started, 1),
        run_id=run_id,
    )
    preserved = preserve_event_log(run_id, events_log)
    outcome["terminal_step"] = terminal_step(preserved)
    outcome.setdefault("status", run_status(
        run_kind, exit_status, state.approved_layers, len(run_layers), str(outcome["terminal_step"])
    ))
    outcome["events_log"] = str(preserved) if preserved else None
    write_outcome(outcome_log, outcome)
    print(f"Run log: {run_log}")
    print(f"Outcome: {outcome_log} ({outcome['status']})")
    if outcome["status"] not in {"completed", "stopped"} or exit_status not in (0, None):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
