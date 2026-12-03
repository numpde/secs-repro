"""The mock offering runs once and never publishes an unmarked result."""

from provider_core.diagnostic_reporting import ReportingSettings

import json
import unittest

from provider_core.analysis import AnalysisOutcomeUnresolved, AnalysisSuccess, PreparedAnalysis
from secs_inference.provider.mock_runner import MESSAGE, RESULT_SCHEMA_ID, MockRunner
from secs_inference.provider.mock_runner_session import MockRunnerSession
from test_sdk_session import Calls, admission, condition


class MockRunnerTests(unittest.IsolatedAsyncioTestCase):
    def session(self, response):
        calls = Calls([], response)

        session = MockRunnerSession(
            new_calls=lambda *, reporting: calls,
            work_seconds=10,
            load_reporting=ReportingSettings
        )

        return (session, calls)

    async def test_preparation_has_no_scientific_call_and_execution_uses_the_plain_mock_operation_once(self):
        expected = {"schema_id": RESULT_SCHEMA_ID, "mock_runner": True, "message": MESSAGE}
        (session, calls) = self.session(expected)
        (acknowledged, instructions) = admission()
        prepared = await session.prepare(acknowledged, instructions, report_condition=condition)

        self.assertEqual(calls.invocations, [])
        self.assertIsInstance(prepared, PreparedAnalysis)
        result = await session.execute(prepared, report_condition=condition)

        self.assertIsInstance(result, AnalysisSuccess)
        self.assertEqual(json.loads(result.result.content), expected)
        self.assertEqual([method for (method, _) in calls.invocations], [MockRunner.run])

        with self.assertRaises(RuntimeError):
            await session.execute(prepared, report_condition=condition)

        await session.retire()

    async def test_unmarked_or_numeric_mock_flag_does_not_become_a_public_result(self):
        expected = {"schema_id": RESULT_SCHEMA_ID, "mock_runner": True, "message": MESSAGE}

        for value in (None, expected | {"mock_runner": 1}, expected | {"unexpected": "detail"}):
            with self.subTest(value=value):
                (session, _) = self.session(value)
                (acknowledged, instructions) = admission()
                prepared = await session.prepare(acknowledged, instructions, report_condition=condition)

                with self.assertRaises(AnalysisOutcomeUnresolved):
                    await session.execute(prepared, report_condition=condition)

                await session.retire()
