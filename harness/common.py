"""HTTP client with at-least-once retries, and a PASS/FAIL report."""
import threading
import time

import httpx


class Api:
    """Retries on network errors and 5xx: exactly what a real till does.
    Safe because every write is idempotent."""

    def __init__(self, base_url: str, timeout: float = 120):
        self.base_url = base_url
        self.timeout = timeout
        self._local = threading.local()
        self.retries_used = 0

    @property
    def http(self) -> httpx.Client:
        if not hasattr(self._local, "client"):
            self._local.client = httpx.Client(base_url=self.base_url, timeout=self.timeout)
        return self._local.client

    def call(self, method: str, path: str, body=None, attempts: int = 10):
        for attempt in range(attempts):
            try:
                r = self.http.request(method, path, json=body)
                if r.status_code < 500:
                    r.raise_for_status()
                    return r.json()
            except httpx.TransportError:
                pass
            self.retries_used += 1
            time.sleep(min(5.0, 0.2 * 2 ** attempt))
        raise RuntimeError(f"{method} {path} failed after {attempts} attempts")

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body)

    def wait_healthy(self, seconds=120):
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                if self.http.get("/health").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(1)
        raise RuntimeError(f"{self.base_url} not healthy")


class Report:
    def __init__(self):
        self.checks = []

    def check(self, name: str, ok: bool, detail: str = ""):
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f"  ({detail})" if detail else ""), flush=True)

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)
