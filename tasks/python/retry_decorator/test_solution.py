import math, time
harness_sleeps = []
time.sleep = lambda s: harness_sleeps.append(s)   # patched before import so any import style sees it
from solution import retry

def harness_close(xs, ys):
    return len(xs) == len(ys) and all(math.isclose(x, y) for x, y in zip(xs, ys))

harness_calls = []
@retry(times=5, exceptions=(ValueError,), delay=0.5, backoff=2)
def harness_flaky(x, y=0):
    "doc here"
    harness_calls.append(1)
    if len(harness_calls) < 4:
        raise ValueError("no")
    return x + y
harness_case = "retry(times=5, exceptions=(ValueError,), delay=0.5, backoff=2) on f(x, y=0) that raises ValueError three times, then returns x + y"
harness_got = harness_flaky(1, y=2)
assert harness_got == 3, f"{harness_case}: f(1, y=2) returned {harness_got!r}, want 3"
assert len(harness_calls) == 4, f"{harness_case}: f was called {len(harness_calls)} times, want 4"
assert harness_close(harness_sleeps, [0.5, 1.0, 2.0]), f"{harness_case}: time.sleep calls {harness_sleeps}, want [0.5, 1.0, 2.0]"
assert harness_flaky.__name__ == "harness_flaky" and harness_flaky.__doc__ == "doc here", \
    f"decorated function has __name__ {harness_flaky.__name__!r} and __doc__ {harness_flaky.__doc__!r}, want the name of the decorated function f ('harness_flaky') and 'doc here'"

harness_sleeps.clear(); harness_errs = []
@retry(times=3, exceptions=(KeyError, ValueError), delay=1, backoff=3)
def harness_always():
    harness_e = (KeyError, ValueError)[len(harness_errs) % 2](len(harness_errs)); harness_errs.append(harness_e); raise harness_e
harness_case = "retry(times=3, exceptions=(KeyError, ValueError), delay=1, backoff=3) on f() that raises KeyError(0), ValueError(1), KeyError(2), ValueError(3), ... on successive calls"
try:
    harness_got = harness_always()
except (KeyError, ValueError) as harness_e:
    assert len(harness_errs) == 3 and harness_e is harness_errs[-1], \
        f"{harness_case}: raised {harness_e!r} after {len(harness_errs)} calls, want KeyError(2), the exception from the 3rd and last call"
else:
    raise AssertionError(f"{harness_case}: returned {harness_got!r}, want the last KeyError re-raised")
assert harness_close(harness_sleeps, [1, 3]), f"{harness_case}: time.sleep calls {harness_sleeps}, want [1, 3]"
harness_sleeps.clear(); harness_errs.clear()
try:
    harness_got = harness_always()
except (KeyError, ValueError):
    pass
else:
    raise AssertionError(f"{harness_case}, calling the decorated f a second time: returned {harness_got!r}, want the last KeyError re-raised")
assert len(harness_errs) == 3 and harness_close(harness_sleeps, [1, 3]), \
    f"{harness_case}, calling the decorated f a second time: {len(harness_errs)} calls with time.sleep calls {harness_sleeps}, want 3 calls and [1, 3] (each call of the decorated function starts again with the initial delay)"

harness_sleeps.clear(); harness_n = []
@retry(times=5, exceptions=(ValueError,), delay=1)
def harness_other():
    harness_n.append(1); raise TypeError("x")
harness_case = "retry(times=5, exceptions=(ValueError,), delay=1) on f() that raises TypeError"
try:
    harness_got = harness_other()
except TypeError:
    pass
else:
    raise AssertionError(f"{harness_case}: returned {harness_got!r}, want TypeError to propagate")
assert len(harness_n) == 1 and harness_sleeps == [], \
    f"{harness_case}: f was called {len(harness_n)} times with time.sleep calls {harness_sleeps}, want 1 call and no sleep (not retried)"

harness_sleeps.clear()
@retry(times=1, delay=1)
def harness_once():
    raise RuntimeError("x")
harness_case = "retry(times=1, delay=1) on f() that raises RuntimeError"
try:
    harness_got = harness_once()
except RuntimeError:
    pass
else:
    raise AssertionError(f"{harness_case}: returned {harness_got!r}, want RuntimeError re-raised")
assert harness_sleeps == [], f"{harness_case}: time.sleep calls {harness_sleeps}, want none (no sleep after the last call)"

harness_sleeps.clear(); harness_d = []
@retry(times=3)
def harness_defaults():
    harness_d.append(1); raise RuntimeError("x")
harness_case = "retry(times=3) (default exceptions, delay and backoff) on f() that raises RuntimeError"
try:
    harness_got = harness_defaults()
except RuntimeError:
    pass
else:
    raise AssertionError(f"{harness_case}: returned {harness_got!r}, want RuntimeError re-raised")
assert len(harness_d) == 3, f"{harness_case}: f was called {len(harness_d)} times, want 3"
assert harness_close(harness_sleeps, [1.0, 2.0]), f"{harness_case}: time.sleep calls {harness_sleeps}, want [1.0, 2.0]"

harness_sleeps.clear(); harness_z = []
@retry(times=3, exceptions=(ValueError,), delay=1)
def harness_returns_none():
    harness_z.append(1)
    if len(harness_z) == 1:
        raise ValueError("x")
harness_case = "retry(times=3, exceptions=(ValueError,), delay=1) on f() that raises ValueError once, then returns None"
try:
    harness_got = harness_returns_none()
except Exception as harness_e:
    raise AssertionError(f"{harness_case}: raised {harness_e!r} after {len(harness_z)} calls, want None after 2 calls") from None
assert harness_got is None and len(harness_z) == 2 and harness_close(harness_sleeps, [1]), \
    f"{harness_case}: returned {harness_got!r} after {len(harness_z)} calls with time.sleep calls {harness_sleeps}, want None after 2 calls and [1]"

harness_sleeps.clear(); harness_z = []
@retry(times=3, delay=1)
def harness_returns_zero():
    harness_z.append(1)
    return 0
harness_case = "retry(times=3, delay=1) on f() that returns 0"
try:
    harness_got = harness_returns_zero()
except Exception as harness_e:
    raise AssertionError(f"{harness_case}: raised {harness_e!r} after {len(harness_z)} calls, want 0 after 1 call") from None
assert harness_got == 0 and len(harness_z) == 1 and harness_sleeps == [], \
    f"{harness_case}: returned {harness_got!r} after {len(harness_z)} calls with time.sleep calls {harness_sleeps}, want 0 after 1 call and no sleep"

for harness_bad in (0, -1):
    try:
        retry(times=harness_bad)
    except ValueError:
        pass
    else:
        raise AssertionError(f"retry(times={harness_bad}): did not raise, want ValueError")
print("harness: all checks passed")
