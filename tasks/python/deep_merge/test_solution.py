import copy
from solution import deep_merge


def harness_check(a, b, want):
    a0, b0 = copy.deepcopy(a), copy.deepcopy(b)
    got = deep_merge(a, b)
    assert got == want, f"deep_merge({a0!r}, {b0!r}): got {got!r}, want {want!r}"
    assert a == a0 and b == b0, f"deep_merge({a0!r}, {b0!r}) modified its inputs: a is now {a!r}, b is now {b!r}; want both unchanged"
    assert got is not a and got is not b, f"deep_merge({a0!r}, {b0!r}) returned {'a' if got is a else 'b'} itself; want a new dict"
    return got


harness_a = {"x": 1, "n": {"p": 1, "q": {"r": 1}}, "l": [1], "only_a": {"k": [1, 2]}}
harness_b = {"y": 2, "n": {"q": {"s": 2}, "t": 3}, "l": [2], "only_b": {"k": [3]}}
harness_a0, harness_b0 = copy.deepcopy(harness_a), copy.deepcopy(harness_b)
harness_want = {"x": 1, "y": 2, "n": {"p": 1, "q": {"r": 1, "s": 2}, "t": 3}, "l": [2],
        "only_a": {"k": [1, 2]}, "only_b": {"k": [3]}}
harness_mutations = [
    ('r["n"]["q"]["r"] = 99', lambda harness_r: harness_r["n"]["q"].__setitem__("r", 99)),
    ('r["l"].append(7)', lambda harness_r: harness_r["l"].append(7)),
    ('r["only_a"]["k"].append(9)', lambda harness_r: harness_r["only_a"]["k"].append(9)),
    ('r["only_b"]["k"].append(9)', lambda harness_r: harness_r["only_b"]["k"].append(9)),
    ('r["n"]["new"] = 1', lambda harness_r: harness_r["n"].__setitem__("new", 1)),
    ('r["x"] = 5', lambda harness_r: harness_r.__setitem__("x", 5)),
]
for harness_text, harness_mutate in harness_mutations:
    harness_r = harness_check(harness_a, harness_b, harness_want)
    harness_mutate(harness_r)
    assert harness_a == harness_a0 and harness_b == harness_b0, (f"r = deep_merge({harness_a0!r}, {harness_b0!r}); {harness_text} changed the inputs: a is now {harness_a!r}, "
                                 f"b is now {harness_b!r}; want a and b unchanged ({harness_a0!r} and {harness_b0!r}): the result must not share dicts or lists "
                                 f"with a or b")
    harness_a, harness_b = copy.deepcopy(harness_a0), copy.deepcopy(harness_b0)

harness_only = {"n": {"m": [1]}}
harness_r = harness_check(harness_only, {}, harness_only)
harness_r["n"]["m"].append(2)
assert harness_only == {"n": {"m": [1]}}, (f"r = deep_merge({{'n': {{'m': [1]}}}}, {{}}); r['n']['m'].append(2) changed a to "
                                   f"{harness_only!r}; want a unchanged ({{'n': {{'m': [1]}}}}): the result must not share dicts or lists "
                                   f"with a or b")
for harness_which in ("a", "b"):
    harness_nested = {"l": [[1], {"d": 1}]}
    harness_args = (harness_nested, {}) if harness_which == "a" else ({}, harness_nested)
    harness_shown = ", ".join(repr(x) for x in harness_args)
    harness_r = harness_check(*harness_args, {"l": [[1], {"d": 1}]})
    harness_r["l"][0].append(2)
    harness_r["l"][1]["d"] = 9
    assert harness_nested == {"l": [[1], {"d": 1}]}, (
        f"r = deep_merge({harness_shown}); r['l'][0].append(2); r['l'][1]['d'] = 9 changed {harness_which} to {harness_nested!r}; "
        f"want {harness_which} unchanged ({{'l': [[1], {{'d': 1}}]}}): the result must not share dicts or lists with a or b, including ones nested in lists")
for harness_which in ("a", "b"):
    harness_nested = {"t": ([1], 2)}
    harness_args = (harness_nested, {}) if harness_which == "a" else ({}, harness_nested)
    harness_shown = ", ".join(repr(x) for x in harness_args)
    harness_r = harness_check(*harness_args, {"t": ([1], 2)})
    harness_r["t"][0].append(3)
    assert harness_nested == {"t": ([1], 2)}, (
        f"r = deep_merge({harness_shown}); r['t'][0].append(3) changed {harness_which} to {harness_nested!r}; "
        f"want {harness_which} unchanged ({{'t': ([1], 2)}}): the result must not share dicts or lists with a or b, including ones nested in tuples")
harness_r = harness_check({"k": 1}, harness_b := {"k": {"z": 1}}, {"k": {"z": 1}})
harness_r["k"]["z"] = 2
assert harness_b == {"k": {"z": 1}}, (f"r = deep_merge({{'k': 1}}, {{'k': {{'z': 1}}}}); r['k']['z'] = 2 changed b to {harness_b!r}; want b "
                              f"unchanged ({{'k': {{'z': 1}}}}): the result must not share dicts or lists with a or b")
harness_check({"k": {"z": 1}}, {"k": None}, {"k": None})
harness_check({"k": {"z": 1}}, {"k": [1]}, {"k": [1]})
harness_check({}, {}, {})
print("harness: all checks passed")
