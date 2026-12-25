"""Run the whole unittest suite across processes.

Discovers the same tests as `python3 -m unittest discover -s tests -p 'test_*.py'`
and runs each test once in a pool of forked workers. The run fails when a
test fails, a module cannot be imported, a worker dies, nothing is discovered, or
the number of finished tests differs from the number discovered.

usage: python3 tests/run_parallel.py [--start DIR] [--pattern GLOB] [--workers N]
"""

import argparse
import io
import multiprocessing
import os
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool

TESTS = []  # filled before the fork, so workers share it by index


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def batches(workers):
    """Group test indexes: one test each, but larger shares of classes with a fixture.

    A class with setUpClass or setUpModule builds its fixture once per batch, so it
    is split into at most one batch per worker instead of one per test.
    """
    groups = {}
    for index, test in enumerate(TESTS):
        cls = type(test)
        shared = ("setUpClass" in vars(cls) or cls.setUpClass.__func__ is not unittest.TestCase.setUpClass.__func__
                  or hasattr(sys.modules.get(cls.__module__), "setUpModule"))
        groups.setdefault((cls.__module__, cls.__qualname__) if shared else index, []).append(index)
    return [share for group in groups.values() for share in (group[n::workers] for n in range(workers)) if share]


def run_batch(indexes):
    """Run some tests with their class and module fixtures; return a plain summary."""
    stream = io.StringIO()
    started = time.monotonic()
    result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
        unittest.TestSuite([TESTS[index] for index in indexes]))
    return {
        "indexes": indexes,
        "seconds": time.monotonic() - started,
        "ran": result.testsRun,
        "ok": result.wasSuccessful(),
        "skipped": [f"{test.id()}: {reason}" for test, reason in result.skipped],
        "output": stream.getvalue(),
    }


def label(indexes):
    first = TESTS[indexes[0]].id()
    return first if len(indexes) == 1 else f"{first.rpartition('.')[0]} ({len(indexes)} tests, shared fixture)"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--start", default="tests")
    parser.add_argument("--pattern", default="test_*.py")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args(argv)

    started = time.monotonic()
    loader = unittest.TestLoader()
    TESTS[:] = flatten(loader.discover(args.start, pattern=args.pattern))
    if loader.errors:
        print("\n".join(loader.errors), file=sys.stderr)
        print(f"FAILED: {len(loader.errors)} test module(s) could not be loaded", file=sys.stderr)
        return 1
    if not TESTS:
        print("FAILED: no tests discovered", file=sys.stderr)
        return 1

    finished, failed, skipped = [], [], []
    # fork: workers inherit the loaded tests instead of importing every module again.
    context = multiprocessing.get_context("fork")
    try:
        with ProcessPoolExecutor(max(1, args.workers), mp_context=context) as pool:
            # Longest work last would leave one worker busy alone, so shared fixtures go first.
            queue = sorted(batches(max(1, args.workers)), key=len, reverse=True)
            for future in as_completed([pool.submit(run_batch, batch) for batch in queue]):
                outcome = future.result()
                finished.append(outcome)
                skipped += outcome["skipped"]
                # A fixture that raises SkipTest reports one skip and runs no tests.
                short = outcome["ran"] != len(outcome["indexes"]) and not outcome["skipped"]
                if short or not outcome["ok"]:
                    failed.append(label(outcome["indexes"]))
                    print(f"FAIL {failed[-1]}\n{outcome['output']}", file=sys.stderr, flush=True)
    except BrokenProcessPool:
        print("FAILED: a test worker died before reporting its result", file=sys.stderr)
        return 1

    for line in skipped:
        print(f"skipped {line}")
    print("slowest:")
    for outcome in sorted(finished, key=lambda o: -o["seconds"])[:10]:
        print(f"  {outcome['seconds']:6.1f}s {label(outcome['indexes'])}")
    reported = sum(len(outcome["indexes"]) for outcome in finished)
    print(f"Ran {reported} of {len(TESTS)} tests in {time.monotonic() - started:.1f}s "
          f"with {args.workers} workers: {len(failed)} failed, {len(skipped)} skipped")
    if reported != len(TESTS):
        print("FAILED: some discovered tests did not report a result", file=sys.stderr)
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
