"""Space account scans across the configured cycle."""

from collections import deque


class ScanSchedule:
    REST_SECONDS = 10

    def __init__(self):
        self.order = deque()
        self.priority = deque()
        self.manual = False
        self.last_started = None
        self.last_finished = None

    def sync(self, active):
        eligible = set(active)
        self.order = deque(email for email in self.order if email in eligible)
        self.order.extend(email for email in active if email not in self.order)
        self.priority = deque(email for email in self.priority if email in eligible)
        if not self.order:
            self.manual = False

    def prioritize(self, email):
        if email not in self.priority:
            self.priority.append(email)

    def next_scan(self, now, interval_seconds):
        if not self.order:
            return None, None
        email = self.priority[0] if self.priority else self.order[0]
        ready = now
        if self.last_started is not None and not self.manual:
            ready = max(ready, self.last_started + interval_seconds / len(self.order))
        if self.last_finished is not None:
            ready = max(ready, self.last_finished + self.REST_SECONDS)
        return email, ready - now

    def start(self, email, now):
        self.last_started = now
        self.order.remove(email)
        self.order.append(email)
        if self.priority and self.priority[0] == email:
            self.priority.popleft()
        self.manual = False
