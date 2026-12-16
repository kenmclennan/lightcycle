import datetime


class TickingClock:
    def __init__(self, start=datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)):
        self._at = start

    def __call__(self):
        self._at += datetime.timedelta(seconds=1)
        return self._at.isoformat()
