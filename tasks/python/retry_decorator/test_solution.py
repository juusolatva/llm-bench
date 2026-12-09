import math, time
harness_sleeps = []
time.sleep = lambda s: harness_sleeps.append(s)   # patched before import so any import style sees it
from solution import retry

def harness_close(xs, ys):
    return len(xs) == len(ys) and all(math.isclose(x, y) for x, y in zip(xs, ys))

def harness_call(f, *args, **kwargs):
    """(result, None) if f(*args, **kwargs) returns, (None, exception) if it raises."""
    try:
        return f(*args, **kwargs), None
    except Exception as e:
        return None, e

def harness_outcome(got, e):
    """What a call did, for failure messages."""
    return f"raised {e!r}" if e is not None else f"returned {got!r}"

def harness_retries_then_returns():
    sleeps = harness_sleeps; sleeps.clear(); calls = []
    @retry(times=5, exceptions=(ValueError,), delay=0.5, backoff=2)
    def flaky(x, y=0):
        "doc here"
        calls.append(1)
        if len(calls) < 4:
            raise ValueError("no")
        return x + y
    case = "retry(times=5, exceptions=(ValueError,), delay=0.5, backoff=2) on f(x, y=0) that raises ValueError three times, then returns x + y"
    got, e = harness_call(flaky, 1, y=2)
    assert e is None and got == 3, f"{case}: f(1, y=2) {harness_outcome(got, e)}, want 3"
    assert len(calls) == 4, f"{case}: f was called {len(calls)} times, want 4"
    assert harness_close(sleeps, [0.5, 1.0, 2.0]), f"{case}: time.sleep calls {sleeps}, want [0.5, 1.0, 2.0]"
    assert flaky.__name__ == "flaky" and flaky.__doc__ == "doc here", \
        f"decorated function has __name__ {flaky.__name__!r} and __doc__ {flaky.__doc__!r}, want 'flaky' and 'doc here'"

def harness_reraises_last():
    sleeps = harness_sleeps; sleeps.clear(); errs = []
    @retry(times=3, exceptions=(KeyError, ValueError), delay=1, backoff=3)
    def always():
        e = (KeyError, ValueError)[len(errs) % 2](len(errs)); errs.append(e); raise e
    case = "retry(times=3, exceptions=(KeyError, ValueError), delay=1, backoff=3) on f() that raises KeyError(0), ValueError(1), KeyError(2), ValueError(3), ... on successive calls"
    got, e = harness_call(always)
    assert len(errs) == 3 and e is errs[-1], \
        f"{case}: {harness_outcome(got, e)} after {len(errs)} calls, want KeyError(2), the exception from the 3rd and last call, re-raised"
    assert harness_close(sleeps, [1, 3]), f"{case}: time.sleep calls {sleeps}, want [1, 3]"
    sleeps.clear(); errs.clear()
    got, e = harness_call(always)
    assert len(errs) == 3 and e is errs[-1] and harness_close(sleeps, [1, 3]), \
        f"{case}, calling the decorated f a second time: {harness_outcome(got, e)} after {len(errs)} calls with time.sleep calls {sleeps}, want KeyError(2) re-raised after 3 calls and [1, 3] (each call of the decorated function starts again with the initial delay)"

def harness_other_exception_propagates():
    sleeps = harness_sleeps; sleeps.clear(); n = []
    @retry(times=5, exceptions=(ValueError,), delay=1)
    def other():
        n.append(1); raise TypeError("x")
    case = "retry(times=5, exceptions=(ValueError,), delay=1) on f() that raises TypeError"
    got, e = harness_call(other)
    assert isinstance(e, TypeError) and len(n) == 1 and sleeps == [], \
        f"{case}: {harness_outcome(got, e)} after {len(n)} calls with time.sleep calls {sleeps}, want TypeError to propagate after 1 call and no sleep (not retried)"

def harness_single_try():
    sleeps = harness_sleeps; sleeps.clear()
    @retry(times=1, delay=1)
    def once():
        raise RuntimeError("x")
    case = "retry(times=1, delay=1) on f() that raises RuntimeError"
    got, e = harness_call(once)
    assert isinstance(e, RuntimeError) and sleeps == [], \
        f"{case}: {harness_outcome(got, e)} with time.sleep calls {sleeps}, want RuntimeError re-raised and no sleep (no sleep after the last call)"

def harness_defaults():
    sleeps = harness_sleeps; sleeps.clear(); d = []
    @retry(times=3)
    def defaults():
        d.append(1); raise RuntimeError("x")
    case = "retry(times=3) (default exceptions, delay and backoff) on f() that raises RuntimeError"
    got, e = harness_call(defaults)
    assert isinstance(e, RuntimeError) and len(d) == 3 and harness_close(sleeps, [1.0, 2.0]), \
        f"{case}: {harness_outcome(got, e)} after {len(d)} calls with time.sleep calls {sleeps}, want RuntimeError re-raised after 3 calls and [1.0, 2.0]"

def harness_returns_none():
    sleeps = harness_sleeps; sleeps.clear(); z = []
    @retry(times=3, exceptions=(ValueError,), delay=1)
    def returns_none():
        z.append(1)
        if len(z) == 1:
            raise ValueError("x")
    case = "retry(times=3, exceptions=(ValueError,), delay=1) on f() that raises ValueError once, then returns None"
    got, e = harness_call(returns_none)
    assert e is None and got is None and len(z) == 2 and harness_close(sleeps, [1]), \
        f"{case}: {harness_outcome(got, e)} after {len(z)} calls with time.sleep calls {sleeps}, want None after 2 calls and [1]"

def harness_returns_zero():
    sleeps = harness_sleeps; sleeps.clear(); z = []
    @retry(times=3, delay=1)
    def returns_zero():
        z.append(1)
        return 0
    case = "retry(times=3, delay=1) on f() that returns 0"
    got, e = harness_call(returns_zero)
    assert e is None and got == 0 and len(z) == 1 and sleeps == [], \
        f"{case}: {harness_outcome(got, e)} after {len(z)} calls with time.sleep calls {sleeps}, want 0 after 1 call and no sleep"

def harness_rejects_bad_times():
    for bad in (0, -1):
        got, e = harness_call(retry, times=bad)
        assert isinstance(e, ValueError), f"retry(times={bad}): {harness_outcome(got, e)}, want ValueError"

harness_retries_then_returns()
harness_reraises_last()
harness_other_exception_propagates()
harness_single_try()
harness_defaults()
harness_returns_none()
harness_returns_zero()
harness_rejects_bad_times()
print("harness: all checks passed")
