"""Replay every recorded Conductor gate transcript through the benchmark runner.

Each fixture is the gate sections of a real run log, ANSI styling included
(see scripts/capture-gate-transcript.py). The replay feeds it to the runner's
Terminal in uneven chunks, so escape sequences split across reads too, and
checks that every gate header, option list and answer prompt a real run has
shown is still recognised, and that the playbook can answer every gate.
"""

from __future__ import annotations

import importlib.util
import random
import re
import sys
import unittest
from pathlib import Path

BENCHMARK_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gate-transcripts"

try:
    import pexpect
except ModuleNotFoundError:  # pexpect is optional for the zero-model suite
    pexpect = None

if pexpect is not None:
    spec = importlib.util.spec_from_file_location("run_fixed_playbook_replay", BENCHMARK_ROOT / "scripts" / "run-fixed-playbook.py")
    runner = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = runner
    spec.loader.exec_module(runner)
else:
    runner = None


class Recorded:
    """A fake child that replays a transcript and records what the runner sends."""

    def __init__(self, text: str, seed: int) -> None:
        generator = random.Random(seed)
        self.chunks, start = [], 0
        while start < len(text):
            size = generator.randint(1, 160)
            self.chunks.append(text[start:start + size])
            start += size
        self.sent: list[str] = []

    def read_nonblocking(self, size: int, timeout: float) -> str:
        if not self.chunks:
            raise pexpect.EOF("end of transcript")
        return self.chunks.pop(0)

    def sendline(self, text: str) -> None:
        self.sent.append(text)


def flow_of(name: str) -> str:
    return "star" if "-star-" in name else "linear"


def replay(text: str, flow: str, seed: int = 7) -> list[str]:
    """Return the gates recognised in ``text``; raise on any unrecognised prompt."""
    terminal = runner.Terminal(Recorded(text, seed), timeout=5, stall=5)
    state = runner.PlaybookState(flow=flow, run_kind="full",
                                 run_layers=("L10-domain", "L20-service", "L30-http"),
                                 intent="Follow the recorded contract.", intent_targets=("requirements",))
    gates = []
    while terminal.expect([runner.GATE_HEADER, runner.EOF]) == 0:
        gate = terminal.match.group("gate")
        gates.append(gate)
        terminal.expect([runner.OPTION_PROMPT])
        options = runner.parse_options(terminal.before)
        numbers = [number for number, _ in options]
        if numbers != list(range(1, len(options) + 1)):
            raise AssertionError(f"{gate}: options did not parse: {options}")
        answer = runner.decide(gate, options, state, terminal.before)
        if answer.option not in numbers:
            raise AssertionError(f"{gate}: playbook chose missing option {answer.option}")
        # Whatever the recorded run selected, its follow-up prompt must be one
        # the runner recognises before the next gate starts.
        if terminal.expect([r"Please provide (?P<field>\w+):", r"(?=Agent: )", runner.EOF]) == 0:
            terminal.expect(runner.field_prompts(terminal.match.group("field")))
        if gate == "layer_approval_gate" and answer.option in (1, 2):
            state.approved_layers += 1
    return gates


@unittest.skipIf(runner is None, "pexpect is unavailable")
class RunnerReplayTests(unittest.TestCase):
    def test_fixtures_exist(self):
        self.assertTrue(sorted(FIXTURES.glob("*.txt")), f"no transcripts under {FIXTURES}")

    def test_every_recorded_gate_and_prompt_is_recognised(self):
        for fixture in sorted(FIXTURES.glob("*.txt")):
            text = fixture.read_text(encoding="utf-8")
            # Independent of the runner's own stripping, so breaking it fails here.
            expected = re.findall(r"Agent: (\w+_gate)", re.sub(r"\x1b\[[0-9;]*m", "", text))
            self.assertTrue(expected, fixture.name)
            for seed in (1, 7, 42):
                with self.subTest(fixture=fixture.name, seed=seed):
                    self.assertEqual(replay(text, flow_of(fixture.name), seed), expected)

    def test_the_styled_free_text_prompt_that_once_timed_out_is_recognised(self):
        text = (FIXTURES / "2026-11-16-contract-incoherence-star-r1.txt").read_text(encoding="utf-8")
        self.assertIn("Finish with \x1b[0m\x1b[2m'.'", text)
        self.assertEqual(replay(text, "star"), ["graphify_update_gate", "confirm_gate"])

    def test_an_unknown_prompt_stops_fast_instead_of_timing_out(self):
        child = Recorded("Agent: x_gate \nPlease confirm the thing [y/N]: ", seed=1)
        child.chunks.append(None)

        def read(size, timeout, chunks=child.chunks):
            chunk = chunks.pop(0) if chunks else None
            if chunk is None:
                raise pexpect.TIMEOUT("no output")
            return chunk

        child.read_nonblocking = read
        terminal = runner.Terminal(child, timeout=60, stall=0)
        terminal.expect([runner.GATE_HEADER])
        with self.assertRaises(runner.UnrecognisedPromptError) as caught:
            terminal.expect([runner.OPTION_PROMPT])
        self.assertIn("[y/N]", caught.exception.tail)

    def test_silent_agent_work_is_not_a_stall(self):
        child = Recorded("Agent: implementor\n  [implementor] Processing (turn 3)...\n", seed=1)
        reads = {"n": 0}

        def read(size, timeout):
            if child.chunks:
                return child.chunks.pop(0)
            reads["n"] += 1
            if reads["n"] > 3:
                raise pexpect.EOF("done")
            raise pexpect.TIMEOUT("no output")

        child.read_nonblocking = read
        terminal = runner.Terminal(child, timeout=60, stall=0)
        self.assertEqual(terminal.expect([runner.GATE_HEADER, runner.EOF]), 1)


if __name__ == "__main__":
    unittest.main()
