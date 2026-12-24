"""Processor and memory use of the server this runs on. Linux only: elsewhere there is nothing to show."""
import os
import time
from collections import deque

EVERY_S, WINDOW_S = 15, 300         # one sample every 15 seconds, the average of 5 minutes is shown


class Usage:
    def __init__(self, proc="/proc"):
        self.proc = proc
        self.samples = deque(maxlen=WINDOW_S // EVERY_S + 1)     # (when, busy, total, own seconds)
        self.sample()

    def _read(self, name):
        with open(os.path.join(self.proc, name)) as f:
            return f.read()

    def sample(self, now=None):
        now = time.monotonic() if now is None else now
        if self.samples and now - self.samples[-1][0] < EVERY_S:
            return
        try:
            # user, nice, system, idle, iowait, irq, softirq, steal; guest time is already part of user
            ticks = [int(n) for n in self._read("stat").split("\n", 1)[0].split()[1:9]]
            idle, stolen = ticks[3] + ticks[4], ticks[7]
        except (OSError, ValueError, IndexError):
            return
        self.samples.append((now, sum(ticks) - idle - stolen, sum(ticks), time.process_time()))

    def _kilobytes(self, name):
        """{field: bytes} of a file such as /proc/meminfo."""
        found = {}
        for line in self._read(name).splitlines():
            key, _, value = line.partition(":")
            if value.endswith(" kB"):
                found[key] = int(value.split()[0]) * 1024
        return found

    def rows(self):
        """Lines for the card on the dashboard."""
        out, own, cores = [], [], os.cpu_count() or 1
        if self.samples:
            first, last = self.samples[0], self.samples[-1]
            if last[2] > first[2]:
                out.append(("CPU", f"{min(max(100 * (last[1] - first[1]) / (last[2] - first[2]), 0), 100):.0f}% of {cores} core{'s' if cores != 1 else ''}"))
                own.append(f"{100 * (last[3] - first[3]) / (last[0] - first[0]) / cores:.1f}% CPU")
            else:
                out.append(("CPU", "being measured"))
        try:
            memory = self._kilobytes("meminfo")
            total, free = memory["MemTotal"], memory["MemAvailable"]
            out.append(("Memory", f"{100 * (total - free) / total:.0f}% of {total / 2**30:.1f} GB"))
            own.append(f"{self._kilobytes('self/status')['VmRSS'] / 2**20:.0f} MB")
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            pass
        return out + ([("SiteWatchBoard", " · ".join(own))] if own else [])
