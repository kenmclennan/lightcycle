import re
from bisect import bisect_right

_ONE_LINE_SPAN = re.compile(r"`([^`\n]+)`")
_RUN = re.compile(r"`+")
_FENCE = re.compile(r"^(?:\s*(?:[-*+]|\d+[.)])\s)*\s*(`{3,}(?=[^`]*$)|~{3,})")
_QUOTE_MARKERS = re.compile(r"^(?:\s*>)+")
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])(?:\s|$)")


class CodeSpans:
    def __init__(self, text):
        self._lines = text.splitlines()

    def by_line(self):
        return [
            (number, span)
            for number, line in enumerate(self._lines, 1)
            for span in _ONE_LINE_SPAN.findall(line)
        ]

    def by_block(self):
        return [pair for block in self._blocks() for pair in self._paired(block)]

    def _blocks(self):
        block = []
        fence = None
        for number, raw in enumerate(self._lines, 1):
            line = _QUOTE_MARKERS.sub("", raw)
            stripped = line.strip()
            if fence:
                if self._closes(stripped, fence):
                    fence = None
                else:
                    yield [(number, stripped)]
                continue
            opening = _FENCE.match(line)
            if opening or not stripped or _LIST_MARKER.match(line):
                yield block
                block = []
            if opening:
                fence = opening.group(1)
            elif stripped:
                block.append((number, stripped))
        yield block

    def _closes(self, stripped, fence):
        return len(stripped) >= len(fence) and not stripped.strip(fence[0])

    def _paired(self, block):
        starts = []
        parts = []
        length = 0
        for _, line in block:
            part = line[:-1].rstrip() if line.endswith("\\") else line
            starts.append(length)
            parts.append(part)
            length += len(part) + 1
        joined = " ".join(parts)
        runs = list(_RUN.finditer(joined))
        pairs = []
        index = 0
        while index < len(runs):
            opening = runs[index]
            index += 1
            for later in range(index, len(runs)):
                if len(runs[later].group()) == len(opening.group()):
                    number = block[bisect_right(starts, opening.start()) - 1][0]
                    pairs.append((number, joined[opening.end():runs[later].start()]))
                    index = later + 1
                    break
        return pairs
