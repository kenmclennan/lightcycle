import string
import unicodedata
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class MentionToken:
    text: Optional[str]

    def opens_a_line_of(self, body):
        if not self.text:
            return False
        return any(self._opens(line.lstrip()) for line in body.splitlines())

    def placement(self, quote=""):
        if not self.text:
            return ""
        return " with %s%s%s at the start of a line" % (quote, self.text, quote)

    def _opens(self, line):
        if not line.startswith(self.text):
            return False
        rest = line[len(self.text):]
        return not rest or self._ends_the_token(rest[0])

    @staticmethod
    def _ends_the_token(char):
        return (
            char.isspace()
            or char in string.punctuation
            or unicodedata.category(char).startswith("P")
        )
