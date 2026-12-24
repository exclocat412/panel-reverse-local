"""Search budgets and a killable Python-re worker; no third-party dependencies."""

import json
import queue
import subprocess
import sys
import threading
import time


SEARCH_TIMEOUT_SECONDS = 20
SEARCH_MAX_VISITS = 100000


class SearchLimitError(Exception):
    pass


class SearchBudget:
    def __init__(self):
        self.deadline = time.monotonic() + SEARCH_TIMEOUT_SECONDS
        self.visits = 0

    def check(self, visits=0):
        self.visits += visits
        if self.visits > SEARCH_MAX_VISITS:
            raise SearchLimitError("Search traversal limit exceeded; narrow path or pattern. Results are incomplete.")
        if time.monotonic() >= self.deadline:
            raise SearchLimitError("Search timed out; narrow path or simplify pattern. Results are incomplete.")


_REGEX_WORKER = """
import json, re, sys
regex = re.compile(json.loads(sys.stdin.readline()))
for request in sys.stdin:
    print('1' if regex.search(json.loads(request)) else '0', flush=True)
"""


class SearchRegex:
    """One worker per Grep call, started only when text needs matching."""
    def __init__(self, pattern, budget):
        self.pattern = pattern
        self.budget = budget
        self.process = None
        self.reader = None
        self.responses = queue.Queue()

    def _read_responses(self):
        while True:
            line = self.process.stdout.readline()
            self.responses.put(line)
            if not line:
                return

    def search(self, line):
        self.budget.check()
        if self.process is None:
            self.process = subprocess.Popen(
                [sys.executable, '-u', '-c', _REGEX_WORKER],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding='ascii',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            self.reader = threading.Thread(target=self._read_responses, daemon=True)
            self.reader.start()
            self.process.stdin.write(json.dumps(self.pattern, ensure_ascii=True) + '\n')
        try:
            self.process.stdin.write(json.dumps(line, ensure_ascii=True) + '\n')
            self.process.stdin.flush()
        except OSError as exc:
            raise RuntimeError("Regex worker failed; search did not complete.") from exc
        try:
            response = self.responses.get(timeout=max(0, self.budget.deadline - time.monotonic()))
        except queue.Empty:
            raise SearchLimitError("Search timed out; narrow path or simplify pattern. Results are incomplete.") from None
        if response not in ('0\n', '1\n'):
            raise RuntimeError("Regex worker failed; search did not complete.")
        return response == '1\n'

    def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            if self.reader is not None:
                self.reader.join()
            try:
                self.process.stdin.close()
            except OSError:
                pass  # The worker may already have exited with a broken pipe.
            self.process.stdout.close()
