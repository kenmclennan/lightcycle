from dataclasses import dataclass
from typing import ClassVar, Tuple


@dataclass(frozen=True)
class IncludeLine:
    PREFIX: ClassVar[str] = "@include "

    name: str

    @classmethod
    def parse(cls, line):
        if not line.startswith(cls.PREFIX):
            return None
        name = line[len(cls.PREFIX):].strip()
        return cls(name) if name else None


class IncludeError(ValueError):
    def __init__(self, name, message):
        super().__init__(message)
        self.name = name

    def reported_in(self, problems):
        return any(
            "@include %s %s" % (self.name, verdict) in problem
            for problem in problems
            for verdict in ("does not resolve", "forms a cycle"))


@dataclass(frozen=True)
class BrokenInclude:
    fragment: str
    line: int
    name: str
    chain: Tuple[str, ...] = ()

    def message(self, available):
        if self.chain:
            return "line %d: @include %s forms a cycle: %s" % (
                self.line, self.name, " -> ".join(self.chain))
        return (
            "line %d: @include %s does not resolve in a pinned bundle "
            "(available fragments: %s)"
            % (self.line, self.name, ", ".join(sorted(available)))
        )


class IncludeGraph:
    def __init__(self, step_texts, fragment_texts):
        self._fragments = fragment_texts
        self._reached_by = {}
        self._broken = {}
        for step, text in sorted(step_texts.items()):
            for _, name in self._includes(text):
                if name in fragment_texts:
                    self._walk(step, name, (name,))

    def steps_reaching(self):
        return {name: sorted(steps) for name, steps in self._reached_by.items()}

    def broken(self):
        return [self._broken[key] for key in sorted(self._broken)]

    @staticmethod
    def _includes(text):
        for number, line in enumerate(text.split("\n"), 1):
            include = IncludeLine.parse(line)
            if include is not None:
                yield number, include.name

    def _walk(self, step, fragment, chain):
        steps = self._reached_by.setdefault(fragment, set())
        already_walked = step in steps
        steps.add(step)
        for number, name in self._includes(self._fragments[fragment]):
            if name in chain:
                self._broken.setdefault(
                    (fragment, number),
                    BrokenInclude(fragment, number, name, chain + (name,)))
            elif name not in self._fragments:
                self._broken.setdefault(
                    (fragment, number), BrokenInclude(fragment, number, name))
            elif not already_walked:
                self._walk(step, name, chain + (name,))
