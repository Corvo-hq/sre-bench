"""Carry the lane write permit into the synchronous Kubernetes clients."""
from contextlib import contextmanager
from contextvars import ContextVar
import subprocess
import time

active_fence = ContextVar("active_fence", default=None)


@contextmanager
def use_fence(fence):
    token = active_fence.set(fence)
    try:
        yield
    finally:
        active_fence.reset(token)


def start_write(lane, argv, **kwargs):
    fence = active_fence.get()
    if fence:
        fence.check(lane)
    process = subprocess.Popen(argv, **kwargs)
    if fence:
        fence.watch(process)
    return process


def run_write(lane, argv, *, input=None, timeout):
    if active_fence.get() is None:
        return subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)
    with start_write(lane, argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE, text=True) as process:
        deadline = time.monotonic() + timeout
        try:
            stdout, stderr = process.communicate(input=input, timeout=timeout)
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.communicate()
            raise
        if time.monotonic() > deadline and process.returncode == 0:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
