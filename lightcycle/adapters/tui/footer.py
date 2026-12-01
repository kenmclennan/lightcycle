import time

from rich.color import Color
from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from lightcycle.adapters.tui.design_system import COLOURS, FOOTER_GLYPHS, GLOBAL_SHORTCUTS
from lightcycle.domain.pool import github_budget_level, phase_failure_duration_text, tick_age_text


class StatusBar(Horizontal):
    def compose(self) -> ComposeResult:
        yield Static(id="status-pool")
        yield Static(id="status-claude")
        yield Static(id="status-hold")
        yield Static(id="status-github")
        yield Static(id="status-doctor")
        yield Static(id="status-config")
        yield Static(id="status-version")
        yield Static(id="status-workflows")
        yield Static(id="status-upgrade")

    def report(
        self,
        *,
        pool_running,
        pool_transition_kind=None,
        pool_transition_expired=False,
        pool_draining_waiting=None,
        breaker_is_open,
        breaker_is_probing,
        breaker_reset_at,
        version,
        upgrade_version,
        upgrade_error=None,
        hold=None,
        config_changed=False,
        github=None,
        doctor_areas=(),
        doctor_summary="",
        doctor_failed=False,
        doctor_age_seconds=None,
        pool_tick_health=None,
        pool_phase_failures=(),
        workflow_updates=0,
    ):
        if pool_transition_kind == "start":
            glyph_key = "pool-start-timed-out" if pool_transition_expired else "pool-starting"
            label = "pool start timed out" if pool_transition_expired else "pool starting"
        elif pool_transition_kind == "stop":
            glyph_key = "pool-stop-timed-out" if pool_transition_expired else "pool-stopping"
            label = "pool stop timed out" if pool_transition_expired else "pool stopping"
        elif pool_draining_waiting is not None:
            glyph_key = "pool-draining"
            label = "pool draining (%s)" % pool_draining_waiting
        elif pool_running and pool_tick_health is not None and pool_tick_health.level == "stalled":
            glyph_key = "pool-stalled"
            label = "pool stalled · %s" % tick_age_text(pool_tick_health.age_seconds)
        elif pool_running and pool_tick_health is not None and pool_tick_health.level == "lagging":
            glyph_key = "pool-lagging"
            label = "pool lagging · %ss ticks" % pool_tick_health.median_seconds
        elif pool_running and pool_phase_failures:
            glyph_key = "pool-phase-failing"
            first = pool_phase_failures[0]
            label = "pool phase failing · %s %s" % (first.phase, phase_failure_duration_text(first))
            if len(pool_phase_failures) > 1:
                label += " +%d" % (len(pool_phase_failures) - 1)
        else:
            glyph_key = "pool-running" if pool_running else "pool-stopped"
            label = "pool running" if pool_running else "pool not running"
        pool_glyph, pool_colour = FOOTER_GLYPHS[glyph_key]
        pool = Text("%s %s" % (pool_glyph, label), style=COLOURS[pool_colour])
        pool.append(" (p)", style=COLOURS["dim"])
        self.query_one("#status-pool", Static).update(pool)

        if breaker_is_open and breaker_is_probing:
            since_ts = time.strftime("%H:%M:%S", time.localtime(breaker_reset_at))
            claude_glyph, claude_colour = FOOTER_GLYPHS["claude-probing"]
            claude_text = "%s claude probing · since %s" % (claude_glyph, since_ts)
        elif breaker_is_open:
            resume_ts = time.strftime("%H:%M:%S", time.localtime(breaker_reset_at))
            claude_glyph, claude_colour = FOOTER_GLYPHS["claude-unavailable"]
            claude_text = "%s claude unavailable · resumes %s" % (claude_glyph, resume_ts)
        else:
            claude_glyph, claude_colour = FOOTER_GLYPHS["claude-available"]
            claude_text = "%s claude available" % claude_glyph
        self.query_one("#status-claude", Static).update(Text(claude_text, style=COLOURS[claude_colour]))

        hold_widget = self.query_one("#status-hold", Static)
        if hold is not None and hold.holding:
            hold_glyph, hold_colour = FOOTER_GLYPHS["pool-holding"]
            text = "%s holding · %d/%d · %s" % (hold_glyph, hold.alive, hold.max_agents, hold.reason)
            hold_widget.update(Text(text, style=COLOURS[hold_colour]))
            hold_widget.display = True
        else:
            hold_widget.update("")
            hold_widget.display = False

        github_widget = self.query_one("#status-github", Static)
        if github is not None and github.known:
            level = github_budget_level(github.remaining, github.reserve, github.low)
            github_glyph, github_colour = FOOTER_GLYPHS["github-" + level]
            text = "%s gh %d%%" % (github_glyph, github.remaining * 100 // github.limit)
            if level == "low":
                text += " · " + time.strftime("%H:%M", time.localtime(github.reset))
            github_widget.update(Text(text, style=COLOURS[github_colour]))
            github_widget.display = True
        else:
            github_widget.update("")
            github_widget.display = False

        doctor_widget = self.query_one("#status-doctor", Static)
        if doctor_failed:
            doctor_widget.update(Text("doctor check failed", style=COLOURS["dim"]))
            doctor_widget.display = True
        elif doctor_areas:
            doctor_glyph, doctor_colour = FOOTER_GLYPHS[
                "doctor-store" if "store" in doctor_areas else "doctor-problems"
            ]
            doctor_label = (
                "doctor" if doctor_age_seconds is None
                else "doctor %s ago" % tick_age_text(doctor_age_seconds)
            )
            doctor_widget.update(
                Text(
                    "%s %s · %s" % (doctor_glyph, doctor_label, doctor_summary),
                    style=COLOURS[doctor_colour],
                )
            )
            doctor_widget.display = True
        else:
            doctor_widget.update("")
            doctor_widget.display = False

        config_widget = self.query_one("#status-config", Static)
        if config_changed:
            config_glyph, config_colour = FOOTER_GLYPHS["config-changed"]
            config_widget.update(
                Text("%s config changed" % config_glyph, style=COLOURS[config_colour])
            )
            config_widget.display = True
        else:
            config_widget.update("")
            config_widget.display = False

        self.query_one("#status-version", Static).update(Text("v%s" % version, style=COLOURS["dim"]))

        workflows_widget = self.query_one("#status-workflows", Static)
        if workflow_updates:
            update_glyph, update_colour = FOOTER_GLYPHS["upgrade-available"]
            workflows_widget.update(
                Text(
                    "%s %d workflow update%s"
                    % (update_glyph, workflow_updates, "" if workflow_updates == 1 else "s"),
                    style=COLOURS[update_colour],
                )
            )
            workflows_widget.display = True
        else:
            workflows_widget.update("")
            workflows_widget.display = False

        upgrade_widget = self.query_one("#status-upgrade", Static)
        if upgrade_version is not None:
            upgrade_glyph, upgrade_colour = FOOTER_GLYPHS["upgrade-available"]
            upgrade_widget.update(
                Text("%s %s" % (upgrade_glyph, upgrade_version), style=COLOURS[upgrade_colour])
            )
            upgrade_widget.display = True
        elif upgrade_error is not None:
            upgrade_widget.update(
                Text("upgrade check failed: %s" % upgrade_error, style=COLOURS["dim"])
            )
            upgrade_widget.display = True
        else:
            upgrade_widget.update("")
            upgrade_widget.display = False


class ShortcutBar(Horizontal):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._shortcuts = ()

    def set_shortcuts(self, shortcuts):
        self._shortcuts = tuple(shortcuts)
        for child in list(self.children):
            child.remove()
        for key, action in self._shortcuts:
            self.mount(Static(key, classes="shortcut-key", markup=False))
            self.mount(Static(action, classes="shortcut-action", markup=False))

    @property
    def shortcuts(self):
        return self._shortcuts


class HealthIcon(Static):
    DEFAULT_CSS = """
    HealthIcon { dock: left; height: 2; margin-right: 1; }
    """

    def show(self, reading):
        if reading is None:
            self.display = False
            return
        text = Text(
            "\n".join(reading.rows),
            style=Style(color=Color.from_rgb(*reading.rgb)),
            no_wrap=True,
        )
        self.styles.width = reading.columns
        self.update(text)
        self.display = True


class DashboardFooter(Vertical):
    def __init__(self, *args, shortcuts=GLOBAL_SHORTCUTS, **kwargs):
        super().__init__(*args, **kwargs)
        self._shortcuts = shortcuts

    def compose(self) -> ComposeResult:
        yield StatusBar(id="status-bar")
        yield ShortcutBar(id="shortcut-bar")

    def on_mount(self) -> None:
        self.query_one(ShortcutBar).set_shortcuts(self._shortcuts)

    def show_health_icon(self, reading):
        icons = self.query(HealthIcon)
        if icons:
            icons.first().show(reading)
            return
        if reading is None:
            return
        icon = HealthIcon()
        self.mount(icon, before=0)
        icon.show(reading)
