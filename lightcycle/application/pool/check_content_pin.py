from lightcycle.application.flow.park_step import ParkInput, ParkStepUseCase
from lightcycle.application.pool.pr_lookups import (
    active_step_any,
    active_step_in_phase,
    latest_step,
)
from lightcycle.config import ConfigError
from lightcycle.domain.feedback import LC_MARKER, parse_decision, parse_decision_sha
from lightcycle.domain.feedback.review_yield import REWORK_DECISION, parse_rework_decision
from lightcycle.domain.work import State
from lightcycle.domain.work.timestamp import parse_timestamp
from lightcycle.ports.github import ReadFailure


class CheckContentPinUseCase:
    def __init__(self, store, github, flow_service, *, trusted_authors):
        self._store = store
        self._trusted_authors = trusted_authors
        self._github = github
        self._flow_service = flow_service

    def _step_for_phase(self, item_id, phase):
        step = active_step_in_phase(self._store, self._flow_service, item_id, phase)
        return step or active_step_any(self._store, item_id)

    def _review_rejected(self, item, phase):
        latest = None
        for step in self._store.children(item.id):
            if step.type != "step" or step.state != State.DONE or step.closed_at is None:
                continue
            if self._flow_service.phase_for(step) != phase:
                continue
            review = self._flow_service.flow_for(step).step_def(step.stage).review
            if not review:
                continue
            at = parse_timestamp(step.closed_at)
            if latest is None or at >= latest[0]:
                latest = (at, step, review)
        if latest is None:
            return False
        outcome = latest[1].outcome
        return outcome is not None and outcome not in latest[2]

    def _keep_paths(self, body):
        kept = set()
        for line in body.splitlines():
            if line.startswith("Keep:"):
                kept |= {p.strip() for p in line[len("Keep:"):].split(",") if p.strip()}
        return kept

    def _recorded_authority(self, item, phase):
        flow = self._flow_service.flow_for(item)
        stages = {
            flow.step_def(s).pr_feedback
            for s in flow.steps()
            if flow.step_def(s).pr_feedback and flow.step_def(s).phase == phase
        }
        paths = set()
        rounds = set()
        for stage in stages:
            for step in self._store.steps_at_step(stage):
                if step.item != item.id:
                    continue
                if flow.step_def(step.stage).phase != phase:
                    continue
                for artifact in self._store.item_artifacts(step.id):
                    if artifact.type != REWORK_DECISION:
                        continue
                    try:
                        sha, path = parse_rework_decision(artifact.value)
                    except ValueError:
                        continue
                    if path:
                        paths.add(path)
                    else:
                        rounds.add(sha)
        return paths, rounds

    def _verdict_keep(self, pr_value, pin):
        top_level = self._github.comments_since(pr_value, 0.0)
        inline = self._github.pull_comments(pr_value, 0.0)
        reviews = self._github.reviews(pr_value, 0.0)
        failure = next(
            (r for r in (top_level, inline, reviews) if isinstance(r, ReadFailure)), None
        )
        if failure is not None:
            return None
        try:
            trusted = {t.casefold() for t in self._trusted_authors()}
        except ConfigError:
            return None
        verdict_seen = False
        kept = set()
        for c in list(top_level) + list(inline):
            if c.author.casefold() not in trusted or LC_MARKER not in c.body:
                continue
            if (
                c.is_top_level
                and not c.path
                and parse_decision(c.body) is None
                and parse_decision_sha(c.body) == pin
            ):
                verdict_seen = True
                kept |= self._keep_paths(c.body)
        return verdict_seen, kept

    def _unauthorized_drops(self, item, phase, pr_value, dropped, pin, review_rejected=False):
        paths, rounds = self._recorded_authority(item, phase)
        if pin in rounds:
            return set(), False, True, set()
        remaining = {f for f in dropped if f not in paths}
        if not remaining or not review_rejected:
            return remaining, False, False, set()
        read = self._verdict_keep(pr_value, pin)
        if read is None:
            return remaining, True, False, set()
        verdict_seen, kept = read
        review_ordered = set()
        if verdict_seen:
            review_ordered = {f for f in remaining if f not in kept}
        return remaining - review_ordered, False, False, review_ordered

    def _landed_on_base(self, pr_value, pin, head, dropped):
        before = self._github.base_copies(pr_value, pin, dropped)
        if isinstance(before, ReadFailure):
            return before
        after = self._github.base_copies(pr_value, head, dropped)
        if isinstance(after, ReadFailure):
            return after
        return {path for path in dropped if before[path] != after[path]}

    def _not_kept(self, pr_value, pin, landed):
        read = self._verdict_keep(pr_value, pin)
        if read is None:
            return set()
        _, kept = read
        return landed - kept

    def execute(self, item, pr_value, phase):
        run = self._store.current_run(item.id, phase)
        if run is None:
            return
        head = self._github.head_sha(pr_value)
        if isinstance(head, ReadFailure):
            return
        if run.pr != pr_value or run.content_pin is None:
            self._store.record_pr_pin(run.id, pr_value, head)
            return
        pin = run.content_pin
        if pin == head:
            return
        if self._review_move(item, pr_value, phase, pin, head):
            self._store.set_content_pin(run.id, head)

    def _review_move(self, item, pr_value, phase, pin, head):
        old_files = self._github.changed_files(pr_value, pin)
        new_files = self._github.changed_files(pr_value, head)
        if isinstance(old_files, ReadFailure) or isinstance(new_files, ReadFailure):
            return False
        dropped = old_files - new_files
        if dropped:
            own = self._github.own_files(pr_value, pin)
            if isinstance(own, ReadFailure):
                return False
            dropped = dropped & own
        if dropped:
            review_rejected = self._review_rejected(item, phase)
            landed = self._landed_on_base(pr_value, pin, head, frozenset(dropped))
            if isinstance(landed, ReadFailure):
                return False
            if landed and review_rejected:
                landed = self._not_kept(pr_value, pin, landed)
            dropped = dropped - landed
        if dropped:
            unauthorized, lookup_failed, round_ordered, review_ordered = self._unauthorized_drops(
                item, phase, pr_value, dropped, pin, review_rejected
            )
            if review_ordered:
                target = self._step_for_phase(item.id, phase) or latest_step(
                    self._store, item.id
                )
                if target is not None:
                    self._store.note_condition(
                        target.id,
                        "PR head moved from %s to %s and dropped: %s - ordered by the rejecting "
                        "review recorded against %s."
                        % (pin, head, ", ".join(sorted(review_ordered)), pin),
                    )
            if round_ordered:
                target = self._step_for_phase(item.id, phase) or latest_step(
                    self._store, item.id
                )
                if target is not None:
                    self._store.note_condition(
                        target.id,
                        "PR head moved from %s to %s and dropped: %s - ordered by the rework "
                        "decision recorded against %s."
                        % (pin, head, ", ".join(sorted(dropped)), pin),
                    )
            reported = unauthorized
            thread_note = (
                " Could not read the PR's review thread to check whether this was ordered."
                if lookup_failed
                else ""
            )
            if reported:
                base_note = (
                    "PR head moved from %s to %s and dropped: %s - a previously-reviewed change "
                    "may have been lost; verify before merging.%s"
                    % (pin, head, ", ".join(sorted(reported)), thread_note)
                )
                step = self._step_for_phase(item.id, phase)
                if step is not None and step.state != State.RUNNING:
                    decision = (
                        "confirm whether the drop of %s was ordered by review, or should be "
                        "restored" % ", ".join(sorted(reported))
                    )
                    observation = (
                        "PR head moved from %s to %s and dropped: %s.%s A file dropped between "
                        "review rounds is commonly review-code ordering its removal in feedback "
                        "and write-code carrying it out - checked the PR's review thread for "
                        "that instruction and did not find one accounting for %s."
                        % (pin, head, ", ".join(sorted(reported)), thread_note,
                           ", ".join(sorted(reported)))
                    )
                    ParkStepUseCase(self._store).execute(
                        ParkInput(step=step.id, observation=observation, decision=decision)
                    )
                else:
                    target = step or latest_step(self._store, item.id)
                    if target is not None:
                        self._store.note_condition(target.id, base_note)
        return True
