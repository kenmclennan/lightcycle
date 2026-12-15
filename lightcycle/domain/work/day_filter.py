import calendar
import datetime
from dataclasses import dataclass
from typing import Dict, List, Optional

KIND_DAY = "day"
KIND_WEEK = "week"
KIND_MONTH = "month"
KIND_ALL = "all"


@dataclass(frozen=True)
class DayFilter:
    kind: str
    start: Optional[datetime.date] = None
    end: Optional[datetime.date] = None

    @classmethod
    def day(cls, d):
        return cls(KIND_DAY, d, d)

    @classmethod
    def week_of(cls, d):
        monday = d - datetime.timedelta(days=d.weekday())
        return cls(KIND_WEEK, monday, monday + datetime.timedelta(days=6))

    @classmethod
    def month_of(cls, d):
        last = calendar.monthrange(d.year, d.month)[1]
        return cls(KIND_MONTH, d.replace(day=1), d.replace(day=last))

    @classmethod
    def all_time(cls):
        return cls(KIND_ALL)

    def contains(self, d) -> bool:
        if self.kind == KIND_ALL:
            return True
        return self.start <= d <= self.end

    @staticmethod
    def _short(d) -> str:
        return "%d %s" % (d.day, d.strftime("%b"))

    def _monday(self):
        return self.start - datetime.timedelta(days=self.start.weekday())

    def label(self, today) -> str:
        if self.kind == KIND_ALL:
            return "All time"
        if self.kind == KIND_DAY:
            return self.start.isoformat()
        if self.kind == KIND_MONTH:
            return "%s %d" % (self.start.strftime("%B"), self.start.year)
        if self.contains(today):
            return "This week (%s to %s)" % (self.start.isoformat(), min(self.end, today).isoformat())
        return "Week of %s (%s to %s)" % (
            self._short(self._monday()), self.start.isoformat(), self.end.isoformat())

    def title(self) -> str:
        if self.kind == KIND_ALL:
            return "All time"
        if self.kind == KIND_DAY:
            d = self.start
            return "%s %d %s %d" % (d.strftime("%A"), d.day, d.strftime("%B"), d.year)
        if self.kind == KIND_MONTH:
            return "%s %d" % (self.start.strftime("%B"), self.start.year)
        return "Week of %s (%s to %s)" % (
            self._short(self._monday()), self.start.isoformat(), self.end.isoformat())


@dataclass(frozen=True)
class DayNode:
    filter: DayFilter
    label: str
    count: int
    depth: int
    parent: Optional[int]


class DayTree:
    @staticmethod
    def build(counts, today, all_label, include_today) -> List[DayNode]:
        counts = dict(counts)
        if include_today and today not in counts:
            counts[today] = 0
        nodes = [DayNode(DayFilter.all_time(), all_label, sum(counts.values()), 0, None)]
        months: Dict[tuple, List[datetime.date]] = {}
        for d in counts:
            months.setdefault((d.year, d.month), []).append(d)
        for key in sorted(months, reverse=True):
            days = months[key]
            month_filter = DayFilter.month_of(days[0])
            month_index = len(nodes)
            nodes.append(DayNode(
                month_filter, month_filter.label(today), sum(counts[d] for d in days), 0, None))
            weeks: Dict[datetime.date, List[datetime.date]] = {}
            for d in days:
                weeks.setdefault(DayFilter.week_of(d).start, []).append(d)
            for monday in sorted(weeks, reverse=True):
                week_days = weeks[monday]
                full = DayFilter.week_of(monday)
                week_filter = DayFilter(
                    KIND_WEEK, max(full.start, month_filter.start), min(full.end, month_filter.end))
                week_label = "This week" if week_filter.contains(today) else "Week of %s" % DayFilter._short(monday)
                week_index = len(nodes)
                nodes.append(DayNode(
                    week_filter, week_label, sum(counts[d] for d in week_days), 1, month_index))
                for d in sorted(week_days, reverse=True):
                    label = "%s %s" % (d.isoformat(), d.strftime("%a"))
                    if d == today:
                        label += "  today"
                    nodes.append(DayNode(DayFilter.day(d), label, counts[d], 2, week_index))
        return nodes

    @staticmethod
    def initial_open(nodes, today) -> set:
        opened = set()
        for index, node in enumerate(nodes):
            if node.filter.kind == KIND_MONTH and node.filter.contains(today):
                opened.add(index)
            elif node.filter.kind == KIND_WEEK and node.filter.contains(today):
                opened.add(index)
        return opened

    @staticmethod
    def cursor_for(nodes, selection, today) -> int:
        if selection is None:
            return 0
        for index, node in enumerate(nodes):
            if node.filter == selection:
                return index
        today_filter = DayFilter.day(today)
        for index, node in enumerate(nodes):
            if node.filter == today_filter:
                return index
        return 0

    @staticmethod
    def ancestors(nodes, index) -> list:
        chain = []
        parent = nodes[index].parent
        while parent is not None:
            chain.append(parent)
            parent = nodes[parent].parent
        return chain
