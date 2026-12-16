LONG_TEXT = " ".join("word%02d" % n for n in range(40))


def painted_text(table):
    return "\n".join(
        "".join(segment.text for segment in table.render_line(line))
        for line in range(table.size.height)
    )


def assert_all_painted(case, table, *others):
    case.assertFalse(table.has_rewrapped_rows())
    painted = painted_text(table)
    for word in LONG_TEXT.split():
        case.assertIn(word, painted)
    for other in others:
        case.assertIn(other, painted)
