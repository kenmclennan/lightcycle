import sys

from lightcycle.application.errors import UseCaseError
from lightcycle.application.flow.complete_step import CompleteStepUseCase
from lightcycle.application.work.reset_item import ResetItemInput, ResetItemUseCase
from lightcycle.cli_commands import COMMANDS, build_parser
from lightcycle.commands import context


_BY_HAND = (
    "remove what is listed above by hand before activating again, "
    "or the new build will reuse it"
)
_GIT_DELETIONS = ("remove-worktree", "delete-branch", "delete-remote-branch", "discard-run")


class ResetCommand:
    def __call__(self, argv):
        args = build_parser(COMMANDS["reset"]).parse_args(argv)
        container = context.container()
        worktrees = context.worktrees()
        use_case = ResetItemUseCase(
            container.store,
            container.workers,
            worktrees,
            container.github,
            CompleteStepUseCase(container.store, context.flow(), worktrees, container.config),
            container.clock,
            container.sleep,
            container.config.shutdown_grace_seconds(),
        )
        try:
            response = use_case.execute(ResetItemInput(item=args.id))
        except UseCaseError as e:
            sys.stderr.write("%s\n" % e)
            return 1
        self._report(response)
        return 1 if response.failures else 0

    def _report(self, response):
        print("reset %s: now %s" % (response.item, response.state))
        self._line("steps removed", response.steps)
        self._line("runs removed", response.runs)
        self._line("workers stopped", response.workers)
        self._line("PRs closed", response.prs_closed)
        self._line("PRs not open", ["%s (%s)" % pr for pr in response.prs_not_open])
        self._line("worktrees removed", response.worktrees)
        self._line("local branches deleted", response.branches)
        self._line("remote branches deleted or already gone", response.remote_branches)
        self._line(
            "step dependencies dropped",
            ["%s needed %s" % (step, " and ".join(needs)) for step, needs in response.dependencies],
        )
        self._line("artifacts kept on the item", response.kept)
        for failure in response.failures:
            sys.stderr.write(
                "failed: %s %s: %s\n" % (failure.action, failure.target, failure.detail))
        if any(f.action in _GIT_DELETIONS for f in response.failures):
            sys.stderr.write("%s\n" % _BY_HAND)

    def _line(self, name, values):
        print("%s: %s" % (name, ", ".join(values) or "none"))


cmd_reset = ResetCommand()
