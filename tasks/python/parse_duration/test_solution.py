from solution import parse_duration

harness_ok = {"1h30m": 5400, "45s": 45, "2h": 7200, "2h5m10s": 7510, "0s": 0, "90m": 5400,
              "1h0m5s": 3605, "100s": 100, "1h1s": 3601, "5m10s": 310}
for harness_s, harness_want in harness_ok.items():
    try:
        harness_got = parse_duration(harness_s)
    except Exception as harness_e:
        raise AssertionError(f"parse_duration({harness_s!r}): raised {harness_e!r}, want {harness_want}") from None
    assert harness_got == harness_want and type(harness_got) is int, f"parse_duration({harness_s!r}): got {harness_got!r}, want {harness_want} (an int)"
for harness_s in ["", "h", "10", "1x", "1m1h", "1s1m", "1s1h", "1h1h", "1m1m", "1s1s", "1H", "1h 30m", "-5s", "1.5h",
                  "1hm", "s5", " 45s", "45s ", "45s\n", "+5s", "1_0s"]:
    try:
        harness_got = parse_duration(harness_s)
    except ValueError:
        continue
    except Exception as harness_e:
        raise AssertionError(f"parse_duration({harness_s!r}): raised {harness_e!r}, want ValueError") from None
    raise AssertionError(f"parse_duration({harness_s!r}): returned {harness_got!r}, want ValueError")
print("harness: all checks passed")
