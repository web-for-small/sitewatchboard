"""Processor and memory use of the server this runs on. Linux only: elsewhere there is nothing to show."""
import os
import time
from collections import deque

EVERY_S, WINDOW_S = 15, 300         # one sample every 15 seconds, the average of 5 minutes is shown and stored
KEEP_S = 30 * 86400                 # stored averages are kept this long


def cores():
    return os.cpu_count() or 1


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

    def now(self):
        """What can be measured here: {cpu, own_cpu (percent of the whole server), memory (percent), memory_total, own_memory (bytes), load, server_s}"""
        found = {}
        if len(self.samples) > 1 and self.samples[-1][2] > self.samples[0][2]:
            first, last = self.samples[0], self.samples[-1]
            found["cpu"] = min(max(100 * (last[1] - first[1]) / (last[2] - first[2]), 0), 100)
            found["own_cpu"] = 100 * (last[3] - first[3]) / (last[0] - first[0]) / cores()
        try:
            memory = self._kilobytes("meminfo")
            found |= {"memory": 100 * (memory["MemTotal"] - memory["MemAvailable"]) / memory["MemTotal"], "memory_total": memory["MemTotal"]}
            found["own_memory"] = self._kilobytes("self/status")["VmRSS"]
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            pass
        try:
            found["load"] = [float(n) for n in self._read("loadavg").split()[:3]]
            found["server_s"] = float(self._read("uptime").split()[0])
        except (OSError, ValueError, IndexError):
            pass
        return found

    def rows(self):
        """Lines for the card on the dashboard."""
        seen, out, own = self.now(), [], []
        if self.samples:
            out.append(("CPU", f"{seen['cpu']:.0f}% of {cores()} core{'s' if cores() != 1 else ''}" if "cpu" in seen else "being measured"))
        if "own_cpu" in seen:
            own.append(f"{seen['own_cpu']:.1f}% CPU")
        if "own_memory" in seen:
            out.append(("Memory", f"{seen['memory']:.0f}% of {seen['memory_total'] / 2**30:.1f} GB"))
            own.append(f"{seen['own_memory'] / 2**20:.0f} MB")
        return out + ([("SiteWatchBoard", " · ".join(own))] if own else [])
