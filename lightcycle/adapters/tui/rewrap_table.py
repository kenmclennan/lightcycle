from rich.padding import Padding
from rich.text import Text
from textual.widgets import DataTable


class RewrapAwareTable(DataTable):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._line_counts = {}

    def add_row(self, *cells, **kwargs):
        row_key = super().add_row(*cells, **kwargs)
        self._line_counts[row_key] = (self._wrap_inputs(row_key), None)
        return row_key

    def remove_row(self, row_key) -> None:
        super().remove_row(row_key)
        self._line_counts.pop(row_key, None)

    def clear(self, columns: bool = False):
        self._line_counts.clear()
        return super().clear(columns=columns)

    def has_rewrapped_rows(self) -> bool:
        rewrapped = False
        for row in self.ordered_rows:
            if not row.height:
                continue
            inputs = self._wrap_inputs(row.key)
            measured, count = self._line_counts.get(row.key, (None, None))
            if inputs != measured:
                count = self._painted_line_count(row.key)
                self._line_counts[row.key] = (inputs, count)
            if count is not None and count != row.height:
                rewrapped = True
        return rewrapped

    def _wrap_inputs(self, row_key):
        return self.get_row(row_key), [column.get_render_width(self) for column in self.ordered_columns]

    def _painted_line_count(self, row_key) -> int:
        cells, widths = self._wrap_inputs(row_key)
        return max(
            len(self.app.console.render_lines(
                Padding(Text.from_markup(cell) if isinstance(cell, str) else cell, (0, self.cell_padding)),
                self.app.console_options.update_width(width),
            ))
            for cell, width in zip(cells, widths)
        )
