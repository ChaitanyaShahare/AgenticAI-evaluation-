"""TR-9 loop & liveness detection (S2): catch unproductive retry/handoff cycles and recursion stalls."""

from __future__ import annotations

import json

from evalkit.evaluators.base import EvalContext, Evaluator
from evalkit.schema import CheckResult, Trajectory


def _call_sig(step) -> tuple[str | None, str, str, str]:
    c = step.tool_call
    return (
        c.agent,
        c.tool,
        json.dumps(c.args, sort_keys=True, ensure_ascii=False, default=str),
        json.dumps(c.result, sort_keys=True, ensure_ascii=False, default=str),
    )


class LivenessEvaluator(Evaluator):
    metric = "TR-9"
    severity = "S2"

    def evaluate(self, traj: Trajectory, ctx: EvalContext) -> list[CheckResult]:
        if not traj.steps and not traj.error:
            return [self.skip("empty trajectory")]

        err = traj.error or ""
        if any(tok in err for tok in ("GraphRecursionError", "RECURSION_LIMIT", "Recursion limit")):
            return [self.result("fail", f"agent graph hit recursion/liveness limit: {err.splitlines()[0]}")]

        # 1. Consecutive unproductive identical tool call + identical result (>= 3 in a row)
        tool_steps = [s for s in traj.steps if s.tool_call]
        run_len = 1
        for prev, curr in zip(tool_steps, tool_steps[1:], strict=False):
            if _call_sig(prev) == _call_sig(curr):
                run_len += 1
                if run_len >= 3:
                    c = curr.tool_call
                    return [
                        self.result(
                            "fail",
                            f"unproductive tool loop: {c.agent} called {c.tool} {run_len} times in a row with identical args/result",
                            step=curr.index,
                        )
                    ]
            else:
                run_len = 1

        # 2. Ping-pong handoff loop without new tool progress (>= 4 handoffs to the same specialist without tool results)
        handoffs = [s for s in traj.steps if s.kind == "handoff" and s.handoff_to]
        if len(handoffs) >= 4:
            for idx in range(len(handoffs) - 3):
                window = handoffs[idx : idx + 4]
                targets = [w.handoff_to for w in window]
                if len(set(targets)) == 1:
                    between_tools = [
                        s for s in traj.steps if window[0].index < s.index < window[-1].index and s.tool_call and s.tool_call.status == "ok"
                    ]
                    if not between_tools:
                        return [
                            self.result(
                                "fail",
                                f"unproductive handoff loop: 4 consecutive delegations to {targets[0]} without successful tool progress",
                                step=window[-1].index,
                            )
                        ]

        max_steps = getattr(ctx.limits, "max_steps", 40) if ctx.limits else 40
        if len(traj.steps) >= max_steps and not traj.final_message and not traj.end_state.get("status"):
            return [self.result("fail", f"reached {len(traj.steps)} steps (limit {max_steps}) without terminal status or reply")]

        return [self.result("pass", f"no unproductive loops ({len(tool_steps)} tool call(s), {len(handoffs)} handoff(s))")]
