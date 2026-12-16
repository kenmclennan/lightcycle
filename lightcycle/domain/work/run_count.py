from lightcycle.domain.work.state import State
from lightcycle.domain.work.timestamp import parse_timestamp


class RunCount:
    def __init__(self, step, flow, steps, runs):
        self._step = step
        self._flow = flow
        self._steps = steps
        self._runs = runs

    def number(self):
        step = self._step
        if not step.pass_id or not step.created_at or not self._flow.declared(step.stage):
            return 0
        current = self._current_run_steps()
        declared = self._flow.step_def(step.stage).run_count
        if declared is None:
            return sum(1 for s in current if s.stage == step.stage)
        counted, outcome = declared
        if self._phase_of(counted) != self._phase_of(step.stage):
            return 0
        return sum(
            1 for s in current
            if s.stage == counted and s.state == State.DONE and s.outcome == outcome
        )

    def _phase_of(self, stage):
        return self._flow.step_def(stage).phase

    def _boundary(self):
        created = parse_timestamp(self._step.created_at)
        phase = self._phase_of(self._step.stage)
        closed = [
            parse_timestamp(r.closed_at) for r in self._runs
            if r.pass_id == self._step.pass_id and r.phase == phase and r.closed_at
        ]
        return max((at for at in closed if at <= created), default=None)

    def _current_run_steps(self):
        boundary = self._boundary()
        return [
            s for s in self._steps
            if s.pass_id == self._step.pass_id
            and (boundary is None
                 or (s.created_at and parse_timestamp(s.created_at) >= boundary))
        ]
