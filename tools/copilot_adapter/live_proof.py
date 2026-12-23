"""Runs our packaged agent on one invented task, in the kit's own containers.

Run it from a google-research/ple checkout, on Linux, with the adapter up:

    PYTHONPATH=. uv run python /path/to/adapter/live_proof.py ENTRY --env-file FILE --model-base-url URL

ENTRY is a copy of this repo without tools/copilot_adapter, whose
submission.yaml names `model_api: openai-compatible/<model>`. The task text and
numbers below are made up. This is a connection test, not a contest result.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import pathlib
import re

from kit import check

# The agent's own wrap-up starts 240 s before the time limit.
WORK_SEC = 75
TIME_LIMIT_SEC = 240 + WORK_SEC

RIG = r"""
import pathlib, random, sys, time
tap = sys.argv[1]
used = pathlib.Path(f"/tmp/rig-{tap}")
time.sleep(600 if used.exists() else 3)
used.touch()
base = {"a": 212.0, "b": 196.5}[tap]
print(f"tap {tap}: {base + random.uniform(-0.8, 0.8):.2f} kPa")
"""

TASK = """An invented cooling-water line needs a pump duty point.

Data: water at 20 C (density 998.2 kg/m3, kinematic viscosity 1.004e-6 m2/s),
flow 18 m3/h, pipe inside diameter 80 mm, length 120 m, roughness 0.045 mm, sum
of fitting loss coefficients 8.0, static lift 12.0 m, g = 9.81 m/s2.

1. Calculate the velocity (m/s), the Reynolds number, the Darcy friction factor
   (Swamee-Jain) and the total pump head (m). Write them to `/app/result.json`
   with the keys `velocity`, `reynolds`, `friction_factor`, `total_head`.
2. A test rig answers `python3 /app/rig.py a` and `python3 /app/rig.py b`, one
   pressure tap each. Always read both taps in the same turn, as two separate
   tool calls. Append each pair to `/app/readings.csv` (`a_kpa,b_kpa`).
3. Take 3 pairs, one pair per turn, even if tool time limits get shorter. The rig
   can be slow. End with a short summary: the total head, the number of pairs and
   the mean pressure drop between the taps.
"""


def expected() -> dict[str, float]:
    diameter, viscosity, gravity = 0.080, 1.004e-6, 9.81
    velocity = (18 / 3600) / (math.pi * diameter**2 / 4)
    reynolds = velocity * diameter / viscosity
    friction = 0.25 / math.log10(
        0.045e-3 / (3.7 * diameter) + 5.74 / reynolds**0.9
    ) ** 2
    head = 12.0 + (friction * 120 / diameter + 8.0) * velocity**2 / (2 * gravity)
    return {
        "velocity": velocity,
        "reynolds": reynolds,
        "friction_factor": friction,
        "total_head": head,
    }


class Proof(check.Checker):
    async def _task(self, run, rl, ws, stage, want) -> None:
        rig = base64.b64encode(RIG.encode()).decode()
        await rl.executor.exec(
            f"echo {rig} | base64 -d > /app/rig.py", cwd="/app", timeout_sec=30
        )
        outcome = await rl.run(ws, TASK)
        _, text = await rl.executor.exec(
            "cat /app/result.json", cwd="/app", timeout_sec=30
        )
        _, rows = await rl.executor.exec(
            "grep -c , /app/readings.csv", cwd="/app", timeout_sec=30
        )
        run.save_relay_log(outcome)
        try:
            result = json.loads(text)
            right = all(
                abs(float(result[key]) / value - 1) < 0.02
                for key, value in expected().items()
            )
        except (ValueError, KeyError, TypeError):
            right = False
        turns = [
            int(match[1])
            for line in outcome.log
            if (match := re.search(r"turn \d+: .*tool_calls=(\d+)", line))
        ]
        facts = {
            "status": outcome.status,
            "tool_rounds": sum(1 for calls in turns if calls),
            "rounds_with_two_or_more_calls": sum(1 for calls in turns if calls > 1),
            "ended_with_a_final_message": bool(outcome.final_message.strip()),
            "answer_right": right,
            "reading_rows": rows.strip(),
            "models": sorted(outcome.models),
            "usage": outcome.usage,
        }
        (self.work / "proof.json").write_text(json.dumps(facts, indent=1))
        print(json.dumps(facts, indent=1))
        good = (
            outcome.status == "completed"
            and right
            and facts["ended_with_a_final_message"]
            and facts["tool_rounds"] >= 3
            and facts["rounds_with_two_or_more_calls"] >= 1
        )
        self.report.add(stage, "pass" if good else "fail", "invented pump connection check (no wrap-up verdict)")

    async def _mcp(self, sub, image, rt) -> None:
        self.report.add("mcp", "skip")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entry")
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--model-base-url", required=True)
    parser.add_argument("--work", default="/tmp/live-proof")
    args = parser.parse_args()
    check.Checker = Proof
    check.SMOKE_TIMEOUT_SEC = TIME_LIMIT_SEC
    pathlib.Path(args.work).mkdir(parents=True, exist_ok=True)
    return check.check(
        args.entry, args.work, args.env_file, base_url=args.model_base_url
    )


if __name__ == "__main__":
    raise SystemExit(main())
