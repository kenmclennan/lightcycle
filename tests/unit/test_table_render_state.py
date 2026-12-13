import unittest

from lightcycle.adapters.tui.table_render_state import TableRenderState


def _allows(shape=("a", "b"), stacked=False, previous=None, **flags):
    previous = previous or TableRenderState(shape=("a", "b"), stacked=False)
    flags.setdefault("needs_rebuild", False)
    return TableRenderState(shape=shape, stacked=stacked).allows_cell_update(previous, **flags)


class TestTableRenderStateAllowsCellUpdate(unittest.TestCase):
    def test_an_unchanged_shape_updates_cells(self):
        self.assertTrue(_allows())
        self.assertTrue(_allows(stacked=True, previous=TableRenderState(("a", "b"), stacked=True)))

    def test_a_changed_shape_rebuilds(self):
        self.assertFalse(_allows(shape=("a", "c")))

    def test_a_table_never_built_rebuilds(self):
        self.assertFalse(_allows(previous=TableRenderState()))

    def test_a_pending_rebuild_rebuilds(self):
        self.assertFalse(_allows(needs_rebuild=True))

    def test_an_initial_render_rebuilds(self):
        self.assertFalse(_allows(initial=True))

    def test_a_stacked_mismatch_rebuilds_in_either_direction(self):
        self.assertFalse(_allows(previous=TableRenderState(("a", "b"), stacked=True)))
        self.assertFalse(_allows(stacked=True))


if __name__ == "__main__":
    unittest.main()
