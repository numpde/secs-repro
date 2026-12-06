"""Discover suites and report failures, including unowned asyncio errors.

Copied from the installed SDK runner: module fixtures stay together, workers
have bounded lifetimes, and nested runners observe each asyncio error once.
Containment and installed-package admission belong to the invoking lane.
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from types import FrameType, TracebackType
from typing import Any, TextIO


class _AsyncioDiagnosticError(RuntimeError):
    """An unowned asyncio ERROR has the same failed-run status as a test error."""


class _UnattributedAsyncioTest(unittest.TestCase):
    """Give outside-case errors unittest's normal traceback-formatting contract."""

    def __str__(self) -> str:
        return "asyncio diagnostic outside any TestCase"

    def shortDescription(self) -> None:
        return None


class _AsyncioDiagnosticObserver(logging.Handler):
    def __init__(self, suite_result: FailureSummaryResult) -> None:
        super().__init__(level=logging.ERROR)
        self.suite_result = suite_result
        self.name = "shared-test-asyncio"

    def emit(self, log_record: logging.LogRecord) -> None:
        # The logger already owns handler ordering. Nested runners consume the
        # event once, without a second global observer stack or module alias.
        observers = [
            log_handler
            for log_handler in logging.getLogger("asyncio").handlers
            if log_handler.name == self.name
        ]

        if (not observers) or (observers[-1] is not self):
            return

        event_exception = None

        if log_record.exc_info:
            event_exception = log_record.exc_info[1]

        # Name where the event surfaced. The chained exception supplies its
        # own type and message; copying them here repeats the same failure.
        original_context = log_record.getMessage()

        event_message = "(no asyncio message)"
        message_lines = original_context.splitlines()

        if message_lines:
            event_message = message_lines[0]

        asyncio_failure = _AsyncioDiagnosticError(
            f"Unowned asyncio ERROR at {log_record.pathname}:{log_record.lineno}: {event_message[:180]}"
        )

        if event_exception is not None:
            asyncio_failure.__cause__ = event_exception

        if "\n" in original_context:
            # Preserve the original handle_traceback, protocol, and transport
            # details in unittest's full error report, not the short index.
            # Bound that remaining context; mark truncation only when text is removed.
            context_limit = 8192

            event_details = original_context.partition('\n')[2]

            if len(event_details) > context_limit:
                event_details = event_details[:context_limit]

                event_details += (
                    "\n"
                    "... further asyncio context truncated"
                )

            asyncio_failure.add_note("Original asyncio event context:\n" + event_details)

        reported_case = self.suite_result._active_test

        if reported_case is None:
            reported_case = self.suite_result._unattributed_asyncio_test

        try:
            raise asyncio_failure
        except _AsyncioDiagnosticError:
            self.suite_result.addError(reported_case, sys.exc_info())
            self.suite_result._asyncio_errored.add(reported_case)


# The complete unittest tracebacks remain above the final, bounded failure
# index. Capture the exception at the original result callback so subtest
# parameters and primary error types survive formatting and exception chaining.
class FailureSummaryResult(unittest.TextTestResult):
    def __init__(self, *runner_arguments: Any, **runner_settings: Any) -> None:
        # unittest owns this constructor, including version-specific options.
        super().__init__(*runner_arguments, **runner_settings)

        self.problems = []
        self._active_test = None
        self._asyncio_errored = set()
        self._unattributed_asyncio_test = _UnattributedAsyncioTest()

    def startTestRun(self) -> None:
        super().startTestRun()
        self._asyncio_logger = logging.getLogger("asyncio")
        self._asyncio_observer = _AsyncioDiagnosticObserver(self)

        self._asyncio_logger.addHandler(self._asyncio_observer)

    def stopTestRun(self) -> None:
        try:
            self._asyncio_logger.removeHandler(self._asyncio_observer)
        finally:
            self._active_test = None

            super().stopTestRun()

    def startTest(self, test_case: unittest.TestCase) -> None:
        self._active_test = test_case

        super().startTest(test_case)

    def addSuccess(self, test_case: unittest.TestCase) -> None:
        # An asyncio ERROR during a method is an error even when its body
        # returns normally. Do not append an erroneous success marker after it.
        if test_case not in self._asyncio_errored:
            super().addSuccess(test_case)

    def _record(
        self,
        failure_kind: str,
        test_case: unittest.TestCase,
        exception_info: tuple[type[BaseException], BaseException, TracebackType | None],
    ) -> None:
        (failure_type, test_exception, exception_traceback) = exception_info

        if isinstance(test_exception, _AsyncioDiagnosticError) and (test_exception.__cause__ is not None):
            # The short index names the cause; the full report retains its chain.
            failure_type = type(test_exception.__cause__)

        failure_reason = str(test_exception).splitlines()

        if failure_reason:
            failure_reason = failure_reason[0].strip()
        else:
            failure_reason = ""

        if not failure_reason:
            failure_reason = "(no exception message)"

        if len(failure_reason) > 240:
            failure_reason = failure_reason[:237] + "..."

        failure_location = "(no traceback)"
        traceback_frames = traceback.extract_tb(exception_traceback)

        for traceback_frame in reversed(traceback_frames):
            path_components = pathlib.Path(traceback_frame.filename).parts

            if "tests" in path_components:
                failure_location = (
                    "/".join(path_components[path_components.index("tests") :]) + f":{traceback_frame.lineno}"
                )

                break

        if (failure_location == "(no traceback)") and traceback_frames:
            traceback_frame = traceback_frames[-1]
            failure_location = f"{pathlib.Path(traceback_frame.filename).name}:{traceback_frame.lineno}"

        self.problems.append((failure_kind, str(test_case), failure_location, failure_type.__name__, failure_reason))

    def addFailure(
        self,
        test_case: unittest.TestCase,
        exception_info: tuple[type[BaseException], BaseException, TracebackType | None],
    ) -> None:
        super().addFailure(test_case, exception_info)
        self._record("FAIL", test_case, exception_info)

    def addError(
        self,
        test_case: unittest.TestCase,
        exception_info: tuple[type[BaseException], BaseException, TracebackType | None],
    ) -> None:
        super().addError(test_case, exception_info)
        self._record("ERROR", test_case, exception_info)

    def addSubTest(
        self,
        test_case: unittest.TestCase,
        subtest: unittest.TestCase,
        exception_info: tuple[type[BaseException], BaseException, TracebackType | None] | None,
    ) -> None:
        # unittest supplies the parent and subtest positionally.
        super().addSubTest(test_case, subtest, exception_info)

        if exception_info is not None:
            failure_kind = "ERROR"

            if issubclass(exception_info[0], test_case.failureException):
                failure_kind = "FAIL"

            self._record(failure_kind, subtest, exception_info)

    def addUnexpectedSuccess(self, test_case: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test_case)

        self.problems.append(
            (
                "UNEXPECTED PASS",
                str(test_case),
                "(no traceback)",
                "UnexpectedSuccess",
                "A test marked as an expected failure passed.",
            )
        )


def print_failure_summary(suite_result: FailureSummaryResult, relative_suite: str, summary_stream: TextIO) -> None:
    if suite_result.wasSuccessful():
        return

    failure_count = len(suite_result.problems)
    case_noun = "cases"

    if failure_count == 1:
        case_noun = "case"

    print(f"=== TEST FAILURE SUMMARY ({relative_suite}): {failure_count} failing {case_noun} ===", file=summary_stream)

    for (failure_kind, case_name, failure_location, failure_type, failure_reason) in suite_result.problems[:25]:
        print(f"  {failure_kind} {case_name}", file=summary_stream)
        print(f"    {failure_location} — {failure_type}: {failure_reason}", file=summary_stream)

    if failure_count > 25:
        print(f"  ... {failure_count - 25} additional failing cases; see the full test log.", file=summary_stream)

    print("=== END TEST FAILURE SUMMARY ===", file=summary_stream)


def _modules(test_suite: unittest.TestSuite) -> dict[str, list[str]]:
    """Keep module fixtures together; each module belongs to exactly one worker."""

    module_cases = {}

    for test_case in test_suite:
        if isinstance(test_case, unittest.TestSuite):
            for (module_name, test_ids) in _modules(test_case).items():
                module_cases.setdefault(module_name, []).extend(test_ids)
        else:
            module_cases.setdefault(type(test_case).__module__, []).append(test_case.id())

    return module_cases


def _run_module(
    *,
    module_name: str,
    test_ids: list[str],
    relative_suite: str,
    top_level: pathlib.Path,
    stop_workers: threading.Event,
) -> tuple[str, int, float, str]:
    """Run the existing installed-package reporter in an isolated process group."""

    started_at = time.monotonic()

    if stop_workers.is_set():
        return (module_name, 1, 0, "Module cancelled before launch\n")

    # CPython's child-process projection preserves the lane's interpreter mode.
    # Forcing -I drops admitted bundle paths; dropping -S changes dependency admission.
    interpreter_options = subprocess._args_from_interpreter_flags()  # noqa: SLF001 -- Reuse CPython's own option inheritance.

    if "-B" not in interpreter_options:
        interpreter_options.append("-B")

    with tempfile.TemporaryFile(mode="w+t") as worker_output:
        worker_process = subprocess.Popen(
            [
                sys.executable,
                *interpreter_options,
                __file__,
                str(top_level / relative_suite),
                "--top-level",
                str(top_level),
                "--module",
                module_name,
                *test_ids,
            ],
            stdout=worker_output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

        try:
            exit_status = 1

            while not stop_workers.is_set():
                if (time.monotonic() - started_at) >= 300:
                    print(f"Module {module_name} exceeded its 300-second budget", file=worker_output)
                    break

                try:
                    exit_status = worker_process.wait(timeout=0.2)

                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            # Also retire descendants left after a worker exits. Module tests
            # retain their own resource cleanup; this bounds the runner's group.
            try:
                os.killpg(worker_process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

            worker_process.wait()

        worker_output.seek(0)

        return (module_name, exit_status, time.monotonic() - started_at, worker_output.read())


def _run_parallel(
    test_suite: unittest.TestSuite,
    relative_suite: str,
    top_level: pathlib.Path,
    worker_count: int
) -> int:
    started_at = time.monotonic()
    module_cases = _modules(test_suite)

    print(
        f"Running {test_suite.countTestCases()} tests in {len(module_cases)} modules with {worker_count} workers",
        flush=True,
    )

    failed_modules = []
    stop_workers = threading.Event()
    worker_pool = ThreadPoolExecutor(max_workers=worker_count)
    previous_term = signal.getsignal(signal.SIGTERM)

    def interrupt(signum: int, traceback_frame: FrameType | None) -> None:
        raise KeyboardInterrupt("Parallel test runner interrupted")

    signal.signal(signal.SIGTERM, interrupt)

    try:
        module_futures = [
            worker_pool.submit(
                _run_module,
                module_name=module_name,
                test_ids=test_ids,
                relative_suite=relative_suite,
                top_level=top_level,
                stop_workers=stop_workers,
            )
            for (module_name, test_ids) in sorted(module_cases.items())
        ]

        for completed_module in as_completed(module_futures):
            (module_name, exit_status, elapsed_seconds, module_report) = completed_module.result()

            print(module_report, end="", flush=True)
            print(f"MODULE_RESULT {module_name} status={exit_status} seconds={elapsed_seconds:.3f}", flush=True)

            if exit_status:
                failed_modules.append(module_name)
    finally:
        stop_workers.set()
        worker_pool.shutdown(wait=True, cancel_futures=True)
        signal.signal(signal.SIGTERM, previous_term)

        print(
            f"SUITE_TIME {relative_suite} mode=parallel workers={worker_count} seconds={time.monotonic() - started_at:.3f}",
            flush=True,
        )

    if failed_modules:
        print("=== TEST FAILURE SUMMARY (parallel modules) ===", file=sys.stderr)

        for module_name in sorted(failed_modules):
            print(f"  FAIL {module_name}; full worker report above", file=sys.stderr)

        print("=== END TEST FAILURE SUMMARY ===", file=sys.stderr)

    return 1 if failed_modules else 0


def run_suite(
    *,
    discovery_root: pathlib.Path,
    top_level: pathlib.Path,
    filename_patterns: list[str],
    worker_count: int,
    test_ids: list[str] | None = None,
) -> int:
    """Run one explicit discovery selection; an empty selection is a failure."""

    if not (worker_count in range(1, 5)):
        raise ValueError("TEST_WORKERS must be 1 through 4")

    discovery_root = discovery_root.resolve(strict=True)
    top_level = top_level.resolve(strict=True)
    relative_suite = str(discovery_root.relative_to(top_level))
    test_loader = unittest.TestLoader()
    test_suite = unittest.TestSuite()

    if test_ids is not None:
        # Internal workers inherit discovery's selection; explicit CLI workers
        # must not name a module outside that same suite.
        suite_module = '.'.join(discovery_root.relative_to(top_level).parts)

        if suite_module and not all(test_id.startswith(suite_module + '.') for test_id in test_ids):
            raise ValueError(f'Cannot run test IDs outside selected suite {relative_suite!r}')

        sys.path.insert(0, str(top_level))
        test_suite.addTests(test_loader.loadTestsFromNames(test_ids))
    else:
        for filename_pattern in filename_patterns:
            discovered_tests = test_loader.discover(
                str(discovery_root),
                pattern=filename_pattern,
                top_level_dir=str(top_level)
            )

            if not (discovered_tests.countTestCases() > 0):
                raise RuntimeError(f"Selected pattern contains no tests: {filename_pattern}")

            test_suite.addTests(discovered_tests)

    if not (test_suite.countTestCases() > 0):
        raise RuntimeError("Selected suite contains no tests")

    if (test_ids is None) and (not test_loader.errors):
        if worker_count > 1:
            return _run_parallel(test_suite, relative_suite, top_level, worker_count)

        print("WARNING: tests are running serially. Use TEST_WORKERS=4 to enable parallel execution.", file=sys.stderr)

    started_at = time.monotonic()

    try:
        suite_result = unittest.TextTestRunner(verbosity=2, resultclass=FailureSummaryResult).run(test_suite)
    finally:
        print(f"SUITE_TIME {relative_suite} mode=serial seconds={time.monotonic() - started_at:.3f}", flush=True)

    print_failure_summary(suite_result, relative_suite, sys.stderr)

    return 0 if suite_result.wasSuccessful() else 1


def main() -> int:
    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument("start", type=pathlib.Path)
    argument_parser.add_argument("--top-level", required=True, type=pathlib.Path)
    argument_parser.add_argument("--pattern", action="append")
    argument_parser.add_argument("--workers", type=int, default=1)
    argument_parser.add_argument("--module", nargs="+")
    runner_arguments = argument_parser.parse_args()
    test_ids = None

    if runner_arguments.module:
        (module_name, *test_ids) = runner_arguments.module

        if not (test_ids and all(test_id.startswith(module_name + ".") for test_id in test_ids)):
            raise ValueError("Module worker identities must belong to one module")

    return run_suite(
        discovery_root=runner_arguments.start,
        top_level=runner_arguments.top_level,
        filename_patterns=runner_arguments.pattern or ["test*.py"],
        worker_count=runner_arguments.workers,
        test_ids=test_ids,
    )


if __name__ == "__main__":
    raise SystemExit(main())
