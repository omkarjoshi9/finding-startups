"""Serialize public HTTP requests per host across workers in one local run."""

import fcntl
import random
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


class ManualRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, *, gap=2, timeout=18, limit=5_000_000, attempts=3):
    """Return bytes. Use only for reviewed public URLs whose terms allow retrieval."""
    queue = Path("runs/queue")
    queue.mkdir(exist_ok=True, parents=True)
    opener = build_opener(ManualRedirect)
    for i in range(min(3, attempts)):
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in ("https", "http") or not host or parsed.username or "%" in host:
            raise ValueError("Expected a public HTTP URL")
        with (queue / host.removeprefix("www.")).open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lock.seek(0)
            wait = float(lock.read() or 0) - time.time()
            if wait > 90:
                raise TimeoutError(f"{host} in backoff for {wait:.0f}s")
            if wait > 0:
                time.sleep(wait)
            delay = gap
            try:
                with opener.open(url, timeout=timeout) as response:
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise ValueError("Public page exceeds configured limit")
                    return data
            except HTTPError as error:
                if error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
                    url = urljoin(url, error.headers["Location"])
                    continue
                if error.code not in (429, 500, 502, 503, 504):
                    raise
                retry = error.headers.get("Retry-After", "0")
                seconds = (
                    int(retry)
                    if retry.isdecimal()
                    else (parsedate_to_datetime(retry) - datetime.now(UTC)).total_seconds()
                )
                delay = max(gap, seconds, 2 ** (i + 1) + random.random())
                if i + 1 >= min(3, attempts):
                    raise
            except (TimeoutError, URLError):
                delay = max(gap, 2 ** (i + 1) + random.random())
                if i + 1 >= min(3, attempts):
                    raise
            finally:
                lock.seek(0)
                lock.truncate()
                lock.write(str(time.time() + delay))
                lock.flush()
    raise ValueError("Unresolved redirect or exhausted request budget")
