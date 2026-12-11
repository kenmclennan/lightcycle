from lightcycle.domain.runs.phase_run import RunState


def prs_of(runs):
    return sum(1 for run in runs if run.pr)


def prs_merged_of(runs):
    return prs_of(run for run in runs if run.state == RunState.MERGED)
