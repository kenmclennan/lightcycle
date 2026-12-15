
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Static

from lightcycle.adapters.tui.design_system import (
    COLOURS,
    CURSOR_GLYPH,
    MODAL_OVERLAY_ALPHA,
)
from lightcycle.domain.work import DayTree
from lightcycle.adapters.tui.row_grid import (
    atomic_column_width,
)

PICKER_CANCELLED = object()
POOL_PROMPT_CANCELLED = object()
POOL_PROMPT_STOP = "stop"
POOL_PROMPT_DRAIN = "drain"
POOL_PROMPT_QUIT_LEAVE = "quit-leave"
POOL_PROMPT_QUIT_STOP = "quit-stop"
POOL_PROMPT_MIN_WIDTH = 52


PICKER_MIN_WIDTH = 40
PICKER_BORDER_WIDTH = 2
PICKER_PADDING_WIDTH = 2
PICKER_CURSOR_PREFIX_WIDTH = 2
PICKER_COLUMN_GAP = 1


class ProjectFilterPicker(ModalScreen):
    CSS = f"""
    ProjectFilterPicker {{
        align: center top;
        background: {COLOURS["bg"]} {int(MODAL_OVERLAY_ALPHA * 100)}%;
        border: none;
    }}
    #picker {{
        width: {PICKER_MIN_WIDTH};
        height: auto;
        margin-top: 4;
        background: {COLOURS["panel"]};
        border: solid {COLOURS["cyan"]};
    }}
    #picker-head {{
        height: 2;
        padding: 0 1;
        color: {COLOURS["cyan"]};
        border-bottom: solid {COLOURS["border"]};
    }}
    .picker-option {{
        height: 1;
        padding: 0 1;
    }}
    #picker-option-label {{
        width: 1fr;
    }}
    .picker-option-count {{
        content-align: right middle;
        color: {COLOURS["dim"]};
    }}
    .picker-option-selected {{
        background: {COLOURS["selected-bg"]};
    }}
    .picker-option-hidden {{
        display: none;
    }}
    #picker-foot {{
        height: 2;
        padding: 0 1;
        color: {COLOURS["dim"]};
        border-top: solid {COLOURS["border"]};
    }}
    """

    BINDINGS = [
        Binding("up", "move_up", "Up", show=False),
        Binding("down", "move_down", "Down", show=False),
        Binding("enter", "apply", "Apply", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, options, heading="Filter by project"):
        super().__init__()
        self._options = options
        self._heading = heading
        self._index = 0
        self._count_width = max(
            1, atomic_column_width([str(count) for _, _, count in options])
        )
        label_width = atomic_column_width([label for _, label, _ in options])
        computed_width = (
            PICKER_BORDER_WIDTH
            + PICKER_PADDING_WIDTH
            + PICKER_CURSOR_PREFIX_WIDTH
            + label_width
            + PICKER_COLUMN_GAP
            + self._count_width
        )
        self._picker_width = max(computed_width, PICKER_MIN_WIDTH)

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(self._heading, id="picker-head")
            for index, (_, label, count) in enumerate(self._options):
                yield PickerOption(label, count, self._count_width, id="picker-option-%d" % index)
            yield Static("↑↓ move · enter apply · esc cancel", id="picker-foot")

    def on_mount(self) -> None:
        self.query_one("#picker").styles.width = self._picker_width
        self._paint_highlight()

    def _paint_highlight(self) -> None:
        for index, option in enumerate(self.query(PickerOption)):
            option.set_highlighted(index == self._index)

    def action_move_down(self) -> None:
        self._index = min(self._index + 1, len(self._options) - 1)
        self._paint_highlight()

    def action_move_up(self) -> None:
        self._index = max(self._index - 1, 0)
        self._paint_highlight()

    def action_apply(self) -> None:
        self.dismiss(self._options[self._index][0])

    def action_cancel(self) -> None:
        self.dismiss(PICKER_CANCELLED)


class DayFilterPicker(ModalScreen):
    CSS = ProjectFilterPicker.CSS.replace("ProjectFilterPicker", "DayFilterPicker")

    BINDINGS = [
        Binding("up", "move_up", "Up", show=False),
        Binding("down", "move_down", "Down", show=False),
        Binding("right", "open_group", "Open", show=False),
        Binding("left", "close_group", "Close", show=False),
        Binding("enter", "apply", "Apply", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    FOOTER = "↑↓ move · →← open/close · enter apply · esc cancel"
    GROUP_KINDS = ("month", "week")

    def __init__(self, nodes, all_value, cursor, opened, heading="Filter by day"):
        super().__init__()
        self._day_nodes = nodes
        self._all_value = all_value
        self._heading = heading
        self._index = cursor
        self._open = set(opened)
        for ancestor in DayTree.ancestors(nodes, cursor):
            self._open.add(ancestor)
        self._count_width = max(1, atomic_column_width([str(n.count) for n in nodes]))
        label_width = atomic_column_width([self._text(i, True) for i in range(len(nodes))])
        computed_width = (
            PICKER_BORDER_WIDTH
            + PICKER_PADDING_WIDTH
            + PICKER_CURSOR_PREFIX_WIDTH
            + label_width
            + PICKER_COLUMN_GAP
            + self._count_width
        )
        footer_width = PICKER_BORDER_WIDTH + PICKER_PADDING_WIDTH + len(self.FOOTER)
        self._picker_width = max(computed_width, footer_width, PICKER_MIN_WIDTH)

    def _is_group(self, index) -> bool:
        return self._day_nodes[index].filter.kind in self.GROUP_KINDS

    def _text(self, index, expanded) -> str:
        node = self._day_nodes[index]
        marker = ""
        if self._is_group(index):
            marker = ("▾ " if expanded else "▸ ")
        return "  " * node.depth + marker + node.label

    def _visible(self, index) -> bool:
        return all(a in self._open for a in DayTree.ancestors(self._day_nodes, index))

    def _visible_indexes(self) -> list:
        return [i for i in range(len(self._day_nodes)) if self._visible(i)]

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(self._heading, id="picker-head")
            for index, node in enumerate(self._day_nodes):
                yield PickerOption(
                    self._text(index, index in self._open), node.count, self._count_width,
                    id="picker-option-%d" % index, hidden=not self._visible(index))
            yield Static(self.FOOTER, id="picker-foot")

    def on_mount(self) -> None:
        self.query_one("#picker").styles.width = self._picker_width
        self._paint()

    def _paint(self) -> None:
        for index in range(len(self._day_nodes)):
            option = self.query_one("#picker-option-%d" % index, PickerOption)
            option.label_text = self._text(index, index in self._open)
            option.set_class(not self._visible(index), "picker-option-hidden")
            option.set_highlighted(index == self._index)

    def action_move_down(self) -> None:
        visible = self._visible_indexes()
        later = [i for i in visible if i > self._index]
        if later:
            self._index = later[0]
            self._paint()

    def action_move_up(self) -> None:
        earlier = [i for i in self._visible_indexes() if i < self._index]
        if earlier:
            self._index = earlier[-1]
            self._paint()

    def action_open_group(self) -> None:
        if self._is_group(self._index) and self._index not in self._open:
            self._open.add(self._index)
            self._paint()

    def action_close_group(self) -> None:
        if self._is_group(self._index) and self._index in self._open:
            self._open.discard(self._index)
            self._paint()
            return
        parent = self._day_nodes[self._index].parent
        if parent is not None:
            self._index = parent
            self._paint()

    def action_apply(self) -> None:
        node = self._day_nodes[self._index]
        self.dismiss(self._all_value if node.filter.kind == "all" else node.filter)

    def action_cancel(self) -> None:
        self.dismiss(PICKER_CANCELLED)


class PoolPromptScreen(ModalScreen):
    CSS = f"""
    PoolPromptScreen {{
        align: center top;
        background: {COLOURS["bg"]} {int(MODAL_OVERLAY_ALPHA * 100)}%;
        border: none;
    }}
    #pool-prompt {{
        width: {POOL_PROMPT_MIN_WIDTH};
        height: auto;
        margin-top: 4;
        background: {COLOURS["panel"]};
        border: solid {COLOURS["cyan"]};
    }}
    #pool-prompt-head {{
        height: 1;
        padding: 0 1;
        color: {COLOURS["cyan"]};
    }}
    #pool-prompt-body {{
        height: auto;
        padding: 0 1;
        color: {COLOURS["text"]};
        border-bottom: solid {COLOURS["border"]};
    }}
    .pool-prompt-option {{
        height: 1;
        padding: 0 1;
    }}
    .pool-prompt-option-selected {{
        background: {COLOURS["selected-bg"]};
    }}
    #pool-prompt-foot {{
        height: 2;
        padding: 0 1;
        color: {COLOURS["dim"]};
        border-top: solid {COLOURS["border"]};
    }}
    """

    BINDINGS = [
        Binding("up", "move_up", "Up", show=False),
        Binding("down", "move_down", "Down", show=False),
        Binding("enter", "apply", "Apply", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, heading, body, options):
        super().__init__()
        self._heading = heading
        self._body = body
        self._options = options
        self._index = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="pool-prompt"):
            yield Static(self._heading, id="pool-prompt-head")
            yield Static(self._body, id="pool-prompt-body")
            for index, (_, label) in enumerate(self._options):
                yield Static(label, classes="pool-prompt-option", id="pool-prompt-option-%d" % index)
            yield Static("↑↓ move · enter apply · esc cancel", id="pool-prompt-foot")

    def on_mount(self) -> None:
        self._paint_highlight()

    def _paint_highlight(self) -> None:
        for index, option in enumerate(self.query(".pool-prompt-option")):
            option.set_class(index == self._index, "pool-prompt-option-selected")
            option.update("%s %s" % (
                CURSOR_GLYPH.glyph if index == self._index else " ", self._options[index][1]))

    def action_move_down(self) -> None:
        self._index = min(self._index + 1, len(self._options) - 1)
        self._paint_highlight()

    def action_move_up(self) -> None:
        self._index = max(self._index - 1, 0)
        self._paint_highlight()

    def action_apply(self) -> None:
        self.dismiss(self._options[self._index][0])

    def action_cancel(self) -> None:
        self.dismiss(POOL_PROMPT_CANCELLED)


def pool_prompt_body(worker_count):
    if worker_count == 0:
        return "No workers are running."
    return "%d worker%s running; %s steps will be reclaimed and re-run." % (
        worker_count, "" if worker_count == 1 else "s",
        "its" if worker_count == 1 else "their")




class PickerOption(Horizontal):
    def __init__(self, label, count, count_width, *, id=None, hidden=False):
        super().__init__(id=id, classes="picker-option picker-option-hidden" if hidden else "picker-option")
        self.label_text = label
        self.count = count
        self.count_width = count_width

    def compose(self) -> ComposeResult:
        yield Static(id="picker-option-label")
        yield Static(str(self.count), classes="picker-option-count")

    def on_mount(self) -> None:
        self.query_one(".picker-option-count", Static).styles.width = self.count_width

    def set_highlighted(self, highlighted) -> None:
        cursor = Text(
            "%s " % CURSOR_GLYPH.glyph, style=COLOURS[CURSOR_GLYPH.colour]
        ) if highlighted else Text("  ")
        label = cursor + Text(self.label_text, style=COLOURS["text"])
        self.query_one("#picker-option-label", Static).update(label)
        self.set_class(highlighted, "picker-option-selected")


