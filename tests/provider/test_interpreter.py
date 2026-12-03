"""Retain SECS scientific selection and correction policy over an async carrier."""

from provider_core.diagnostic_reporting import ReportingSettings

from provider_core.interpreter_settings import InterpreterSettings
from secs_inference.provider.interpreter_config import interpreter_policy

from copy import deepcopy
import json
from itertools import count
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember
from secs_inference.provider.input_operations import SelectedRepresentation
from nmr_input.refs import SourceRef
from nmr_diagnostics import Sensitivity, render, snapshot
from secs_inference.provider.interpreter import InterpretationFailed, InterpretationSession, PreparationRejected


_call_ids = count()


def tool(name, arguments, call_id=None):
    call_id = call_id or f'auto-call-{next(_call_ids)}'

    return {
        'role': 'assistant',
        'tool_calls': [
            {'id': call_id, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(arguments)}}
        ],
    }


def selection(
    *,
    representation_id='opaque-spectrum',
    formula='C2H6O',
    explanation='The selected representation is the proton spectrum.',
    processing='as_stored',
    evidence=None,
    call_id=None,
):
    return tool(
        'select_representation',
        {
            'representation_id': representation_id,
            'formula': formula,
            'formula_evidence': evidence or {'kind': 'job_specification', 'quote': formula},
            'processing': processing,
            'explanation': explanation,
        },
        call_id,
    )


async def _accept_selection(action):
    return action


class ScriptedChat:
    identity = '{}'
    retirement_confirmed = True

    def __init__(self, *turns):
        self.turns = iter(turns)
        self.requests = []
        self.deadlines = []

    async def complete(self, messages, tools, *, not_after=None):
        self.requests.append(deepcopy(messages))
        self.deadlines.append(not_after)

        return next(self.turns)

    async def retire(self):
        pass


class InterpreterTests(unittest.IsolatedAsyncioTestCase):
    def _session(self, chat, inspect=lambda source: {}):
        async def inspect_with_deadline(source, _deadline):
            return inspect(source)

        return InterpretationSession(
            InterpreterSettings(
                (lambda **_: chat,),
                policy=interpreter_policy(timeout_seconds=3, context_bytes=1000000),
                secrets=()
            ),
            "Find C2H6O",
            (
                UploadMember("upload:first", "carbon distractor", 4, None),
                UploadMember("upload:second", "proton choices", 10, None),
            ),
            inspect_with_deadline,
            deadline=monotonic() + 3,
            reporting=ReportingSettings(),
        )

    async def test_inspection_selects_among_distractors_and_preserves_every_description(self):
        chat = ScriptedChat(
            tool('inspect_source', {'source': {'upload_ref': 'upload:second', 'member': None}}),
            selection(
                representation_id='opaque-experiment-2',
                explanation='Experiment 2 identifies proton data.',
                call_id='choice',
            ),
        )

        inspected = []

        def inspect(source):
            inspected.append(source)

            return {'members': ['experiment1/carbon.jdx', 'experiment2/spectrum.jdx']}

        decision = await self._session(chat, inspect).run(_accept_selection)

        self.assertEqual(decision.representation_id, 'opaque-experiment-2')
        self.assertEqual(inspected, [SourceRef('upload:second')])
        initial = chat.requests[0][1]['content']

        self.assertIn('carbon distractor', initial)
        self.assertIn('proton choices', initial)
        self.assertIn('experiment1/carbon.jdx', chat.requests[1][-2]['content'])

    async def test_selection_preserves_identity_formula_reason_and_processing(self):
        decision = await (
            self
            ._session(
                ScriptedChat(
                    selection(
                        representation_id='opaque-bruker-pair',
                        processing='as_stored',
                        explanation='This processed pair identifies proton data.',
                    )
                )
            )
            .run(_accept_selection)
        )

        self.assertEqual(
            decision,
            SelectedRepresentation(
                'opaque-bruker-pair',
                'C2H6O',
                {'kind': 'job_specification', 'quote': 'C2H6O'},
                'as_stored',
                'This processed pair identifies proton data.',
            ),
        )

    async def test_selection_rejection_returns_to_its_call_without_resetting_turn_budget(self):
        choice = selection(explanation='Description identifies proton.', call_id='selected')

        chat = ScriptedChat(
            choice,
            tool('report_interpretation_problem', {'explanation': 'No supported proton data was established.'})
        )

        session = self._session(chat)
        deadline = session.deadline

        async def reject(decision):
            self.assertIsInstance(decision, SelectedRepresentation)
            raise PreparationRejected('The selected file contains carbon, not proton data.')

        with self.assertRaises(InterpretationFailed):
            await session.run(reject)

        self.assertEqual(
            chat.requests[1][-2],
            {
                'role': 'tool',
                'tool_call_id': 'selected',
                'content': 'The selected file contains carbon, not proton data.',
            },
        )

        prior_call = chat.requests[1][-3]['tool_calls'][0]

        self.assertEqual(prior_call['id'], 'selected')
        self.assertEqual(json.loads(prior_call['function']['arguments'])['formula'], 'C2H6O')
        self.assertEqual(session.deadline, deadline)
        self.assertTrue(all((value <= deadline) for value in chat.deadlines))
        self.assertEqual(len(chat.requests), 2)

    async def test_budget_exhaustion_is_not_an_input_problem(self):
        chat = ScriptedChat(*(tool('invent_reader', {}) for _ in range(3)))

        with self.assertRaises(InterpretationFailed) as caught:
            await self._session(chat).run(_accept_selection)

        self.assertIn(
            'selecting an input representation',
            render(snapshot(caught.exception), allowed=frozenset({Sensitivity.PUBLIC})),
        )

    async def test_expired_interpretation_budget_does_not_call_the_model(self):
        chat = ScriptedChat()
        session = self._session(chat)
        session.deadline = monotonic() - 1

        with self.assertRaises(InterpretationFailed) as caught:
            await session.run(_accept_selection)

        self.assertIn(
            'selecting an input representation',
            render(snapshot(caught.exception), allowed=frozenset({Sensitivity.PUBLIC})),
        )

        self.assertEqual(chat.requests, [])

    async def test_repair_feedback_distinguishes_unknown_tools_and_text_constraints(self):
        valid = {
            'representation_id': 'opaque-spectrum',
            'formula': 'C2H6O',
            'formula_evidence': {'kind': 'job_specification', 'quote': 'C2H6O'},
            'processing': 'as_stored',
            'explanation': 'Proton spectrum.',
        }

        cases = [(tool('invent_reader', {}), 'available provider tool')]

        for (value, reason) in (
            (5, 'formula field must be text'),
            ('', 'formula field must not be empty'),
            ('\x00', 'formula field contains control characters'),
            ('x' * 65537, '65536-character limit'),
        ):
            cases.append((tool('select_representation', valid | {'formula': value}), reason))

        for (call, reason) in cases:
            with self.subTest(reason=reason):
                chat = ScriptedChat(
                    call,
                    tool('report_interpretation_problem', {'explanation': 'Cannot establish an input.'})
                )

                with self.assertRaises(InterpretationFailed):
                    await self._session(chat).run(_accept_selection)

                self.assertIn(reason, chat.requests[-1][-2]['content'])

    async def test_malformed_json_arguments_get_correction_in_a_valid_conversation(self):
        malformed = tool('inspect_source', {})
        malformed['tool_calls'][0]['function']['arguments'] = 'not JSON'

        chat = ScriptedChat(
            malformed,
            tool('report_interpretation_problem', {'explanation': 'No supported source established.'})
        )

        with self.assertRaises(InterpretationFailed):
            await self._session(chat).run(_accept_selection)

        self.assertIn('encode JSON', chat.requests[1][-2]['content'])

    async def test_broken_selection_construction_is_not_sent_to_the_model_for_repair(self):
        chat = ScriptedChat(selection())
        session = self._session(chat)

        with patch(
            'secs_inference.provider.interpreter.SelectedRepresentation',
            side_effect=TypeError('broken wiring')
        ):
            with self.assertRaisesRegex(TypeError, 'broken wiring'):
                await session.run(_accept_selection)

        self.assertEqual(len(chat.requests), 1)
        self.assertEqual(session.conversation.correction_failures, ())

    async def test_unserializable_member_is_corrected_before_source_access(self):
        chat = ScriptedChat(
            tool('inspect_source', {'source': {'upload_ref': 'upload:second', 'member': '\ud800'}}),
            selection(representation_id='opaque-proton'),
        )

        decision = await (
            self
            ._session(chat, lambda _: self.fail('Malformed source reached inspection'))
            .run(
                _accept_selection
            )
        )

        self.assertEqual(decision.representation_id, 'opaque-proton')
        self.assertIn('not valid Unicode', chat.requests[1][-2]['content'])

    async def test_nontext_tool_arguments_are_not_replayed_as_an_assistant_message(self):
        malformed = tool('inspect_source', {})
        malformed['tool_calls'][0]['function']['arguments'] = {}
        session = self._session(ScriptedChat(malformed))

        with self.assertRaises(InterpretationFailed):
            await session.run(_accept_selection)

        self.assertEqual(session.conversation.correction_failures, ())

    async def test_ambiguous_call_identity_is_not_admitted_to_the_conversation(self):
        message = tool('inspect_source', {})
        message['tool_calls'] *= 2
        session = self._session(ScriptedChat(message))

        with self.assertRaises(InterpretationFailed):
            await session.run(_accept_selection)

        self.assertEqual(session.conversation.correction_failures, ())

    async def test_download_outage_never_becomes_semantic_feedback(self):
        chat = ScriptedChat(tool('inspect_source', {'source': {'upload_ref': 'upload:second', 'member': None}}))

        def inspect(source):
            raise OSError('store unavailable')

        session = self._session(chat, inspect)

        with self.assertRaises(OSError):
            await session.run(_accept_selection)

        self.assertEqual(len(chat.requests), 1)
        self.assertEqual(session.conversation.correction_failures, ())
