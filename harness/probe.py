"""Proves no reader ever sees a partly applied batch.

A writer uploads "probe" batches for a dedicated store: every batch is exactly
PROBE_BATCH sales of 1 minor unit. If batches are all-or-nothing, the probe
store's total is always a multiple of PROBE_BATCH and never goes down.
A reader polls that total at a fixed rate while the main load runs.
"""
import threading
import time

from common import Api

PROBE_STORE = 9999
PROBE_DAY = "2027-01-01"      # never closed during a run
PROBE_BATCH = 100


class Probe:
    def __init__(self, base_url: str, reads_per_second: float = 50, readers: int = 2):
        self.api = Api(base_url)
        self.reader_api = Api(base_url)
        self.readers = readers
        self.interval = readers / reads_per_second   # each reader does its share
        self.stop = threading.Event()
        self.reads = 0
        self.violations = []
        self.batches_sent = 0
        self.started = None
        self.finished = None
        self._threads = []
        self._lock = threading.Lock()

    def _writer(self):
        n = 0
        while not self.stop.is_set():
            events = [{"event_id": f"probe-{n}-{i}", "type": "sale", "store_id": PROBE_STORE,
                       "occurred_at": f"{PROBE_DAY}T12:00:00", "amount_minor": 1}
                      for i in range(PROBE_BATCH)]
            self.api.post("/events/batch", {"events": events})
            self.batches_sent += 1
            n += 1
            time.sleep(0.5)

    def _reader(self):
        last = 0
        next_at = time.perf_counter()
        while not self.stop.is_set():
            total = self.reader_api.get(f"/stores/{PROBE_STORE}/days/{PROBE_DAY}")["own"]["net_minor"]
            with self._lock:
                self.reads += 1
            if total % PROBE_BATCH != 0 or total < last:
                self.violations.append({"seen": total, "previous": last})
            last = total
            next_at += self.interval
            time.sleep(max(0.0, next_at - time.perf_counter()))

    def start(self):
        self.started = time.perf_counter()
        for target in [self._writer] + [self._reader] * self.readers:
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)

    def finish(self):
        self.stop.set()
        for t in self._threads:
            t.join(timeout=30)
        self.finished = time.perf_counter()

    @property
    def achieved_rps(self) -> float:
        return self.reads / max(0.001, self.finished - self.started)
