from enum import Enum

from lightcycle.domain.feedback import HELD_COMMENT_ORIGIN_LABEL as HELD_COMMENT_ORIGIN_LABEL
from lightcycle.domain.feedback import RETRO_ORIGIN_LABEL as RETRO_ORIGIN_LABEL

AUDIT_STEP = "audit"
MATERIAL_AUDIT_STEP = "material-audit"
FINDINGS_STEP = "review-findings"
SUMMARY_ORIGIN_LABEL = "summary-origin"
SCHEDULE_ORIGIN_LABEL = "schedule-origin"
SCHEDULE_GUARD_LABEL_PREFIX = "schedule-guard:"
DAILY_SUMMARY_STEP = "daily-summary"
HELD_COMMENT_STEP = "review-held-comment"
TRIAGE_HELD_COMMENT_STEP = "triage-held-comment"
LIFECYCLE_ORIGIN_LABEL = "lifecycle-origin"
LIFECYCLE_FAILURE_STEP = "review-lifecycle-failure"
OVERTAKEN_COMMENTS_ORIGIN_LABEL = "overtaken-comments-origin"
OVERTAKEN_COMMENTS_STEP = "review-overtaken-comments"

ENGINE_STEP_DISPLAY = {
    AUDIT_STEP: "Auditing recent work",
    MATERIAL_AUDIT_STEP: "Auditing guidance and workflows",
    FINDINGS_STEP: "Review the findings",
    DAILY_SUMMARY_STEP: "Writing the daily summary",
    HELD_COMMENT_STEP: "A reviewer's comment needs you",
    TRIAGE_HELD_COMMENT_STEP: "Judging a reviewer's comment",
    LIFECYCLE_FAILURE_STEP: "Look into a failed maintenance run",
    OVERTAKEN_COMMENTS_STEP: "Check PR comments a close overtook",
}

ENGINE_STEP_OUTCOMES = {
    AUDIT_STEP: ("findings", "clean"),
    MATERIAL_AUDIT_STEP: ("findings", "clean"),
    FINDINGS_STEP: ("done", "filed", "reviewed"),
    DAILY_SUMMARY_STEP: ("done", "abandoned"),
    HELD_COMMENT_STEP: ("dealt", "superseded", "withdrawn", "reject"),
    TRIAGE_HELD_COMMENT_STEP: ("asks", "quiet", "superseded", "withdrawn", "reject"),
    LIFECYCLE_FAILURE_STEP: ("done",),
    OVERTAKEN_COMMENTS_STEP: ("done",),
}

ENGINE_STEP_DISPOSITIONS = {
    DAILY_SUMMARY_STEP: {"abandoned": "abandoned"},
    HELD_COMMENT_STEP: {"superseded": "abandoned", "withdrawn": "abandoned", "reject": "abandoned"},
    TRIAGE_HELD_COMMENT_STEP: {"superseded": "abandoned", "withdrawn": "abandoned", "reject": "abandoned"},
}


def engine_display_of(step):
    return ENGINE_STEP_DISPLAY.get(step)


def engine_outcomes_of(step):
    return ENGINE_STEP_OUTCOMES.get(step)


def engine_outcomes_for_node(store, node):
    labels = store.labels_of(node.item)
    if node.stage in (AUDIT_STEP, MATERIAL_AUDIT_STEP, FINDINGS_STEP) and RETRO_ORIGIN_LABEL in labels:
        return engine_outcomes_of(node.stage)
    if node.stage == DAILY_SUMMARY_STEP and SUMMARY_ORIGIN_LABEL in labels:
        return engine_outcomes_of(node.stage)
    if node.stage in (HELD_COMMENT_STEP, TRIAGE_HELD_COMMENT_STEP) and HELD_COMMENT_ORIGIN_LABEL in labels:
        return engine_outcomes_of(node.stage)
    if node.stage == LIFECYCLE_FAILURE_STEP and LIFECYCLE_ORIGIN_LABEL in labels:
        return engine_outcomes_of(node.stage)
    if node.stage == OVERTAKEN_COMMENTS_STEP and OVERTAKEN_COMMENTS_ORIGIN_LABEL in labels:
        return engine_outcomes_of(node.stage)
    return None


class StepKind(Enum):
    WORKFLOW = "workflow"
    ENGINE_FINDINGS = "engine-findings"

    @staticmethod
    def of(node):
        if node.stage == FINDINGS_STEP:
            return StepKind.ENGINE_FINDINGS
        return StepKind.WORKFLOW
