"""Independent conversation failures cannot skip source retirement."""

from provider_core.diagnostic_reporting import ReportingSettings

from provider_core.interpreter_settings import InterpreterSettings
from secs_inference.provider.interpreter_config import interpreter_policy

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from secs_inference.provider.session import SecsSession


class SourceRetirementTests(unittest.IsolatedAsyncioTestCase):
    async def test_grouped_chat_fatal_failure_does_not_skip_source_retirement(self):
        failure = BaseExceptionGroup("contained fixture exit", [SystemExit("private fixture detail")])
        chat = SimpleNamespace(retire=AsyncMock(side_effect=failure))
        sources = SimpleNamespace(retire=AsyncMock())

        session = SecsSession(
            new_calls=lambda *, reporting: None,
            new_sources=lambda _job: sources,
            work_seconds=1,
            interpretation_seconds=1,
            interpreter_settings=InterpreterSettings(
                (lambda **_: None,),
                policy=interpreter_policy(timeout_seconds=1, context_bytes=1000000),
                secrets=()
            ),
            load_reporting=ReportingSettings,
        )

        session.sources = sources
        session._conversation = chat

        with self.assertRaises(BaseExceptionGroup) as caught:
            await session.retire()

        sources.retire.assert_awaited_once_with()
        self.assertIs(caught.exception.exceptions[0], failure.exceptions[0])
