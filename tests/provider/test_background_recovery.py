"""Background retry timing respects server advice without changing admission."""

import asyncio
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.api import ApiFailure, ProviderAPI
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.transport import HttpResponse, HttpTransport
from secs_inference.provider.config import HelloPolicy
from secs_inference.provider.main import _recovered_notice, _retry_notice
from secs_inference.provider.process import publish_hello_until_stopped, wait_until_stopped
from secs_inference.provider.runtime import run_execution
from tls_fixture import _write_test_certificates


class BackgroundRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def run_failure(self, route, headers, *, admitted=True, status=429):
        stop = asyncio.Event()
        failure = ApiFailure('contact the provider API', 'fixture failure')
        api = type('API', (), {})()
        async def fail(**_kwargs):
            raise failure
        async def retire(**_ownership):
            # Transport retirement may reveal the original response head late.
            failure.response = HttpResponse(status, headers, b'')
        api.jobs = AsyncMock(side_effect=fail)
        api.publish_hello = AsyncMock(side_effect=fail)
        api.retire = AsyncMock(side_effect=retire)
        api.can_retry_job_discovery = lambda actual: actual is failure and admitted
        api.can_refresh_hello = lambda actual: actual is failure and admitted
        waits = []
        async def observe_wait(event, seconds):
            waits.append(seconds)
            event.set()
        if route == 'hello':
            target = 'provider_core.hello_publisher.HelloPublisher.pause'
            async def observe_pause(seconds):
                await observe_wait(stop, seconds)
                return True
            wait = observe_pause
            run = lambda: publish_hello_until_stopped(api=api, provider_ref='provider:test',
                policy=HelloPolicy('SECS', 'Test', 60, 1), stop=stop)
        else:
            target = 'secs_inference.provider.runtime.wait_until_stopped'
            wait = observe_wait
            run = lambda: run_execution(api=api, scope=None, claims=None, stop=stop, poll_seconds=1,
                                        assemble=None, worker=None, startup_seconds=1, prose_services=())
        with patch(target, side_effect=wait):
            if admitted:
                await run()
            else:
                with self.assertRaises(ApiFailure) as caught:
                    await run()
                self.assertIs(caught.exception, failure)
        self.assertEqual(api.retire.await_count, 2 if route == 'hello' else 1)
        return waits

    async def test_late_server_retry_after_is_the_minimum_for_both_loops(self):
        for route in ('hello', 'discovery'):
            with self.subTest(route=route):
                self.assertEqual(await self.run_failure(route, ((b'retry-after', b'600'),)), [600])
                self.assertEqual(await self.run_failure(route, ((b'retry-after', b'600'),), status=503), [600])
                self.assertEqual(await self.run_failure(route, ((b'retry-after', b'invalid'),)), [1])
                self.assertEqual(await self.run_failure(route, ()), [1])
                self.assertEqual(await self.run_failure(route, ((b'retry-after', b'600'),), admitted=False), [])

    async def test_stop_interrupts_a_long_wait(self):
        stop = asyncio.Event()
        task = asyncio.create_task(wait_until_stopped(stop, 600))
        await asyncio.sleep(0)
        stop.set()
        await asyncio.wait_for(task, 1)

    async def test_failed_hello_refresh_rebuilds_the_current_offering(self):
        stop = asyncio.Event()
        failure = ApiFailure('contact the provider API', 'fixture failure')
        api = type('API', (), {})()
        publications = 0
        current_offering = 'first'
        async def publish(**_presentation):
            nonlocal publications, current_offering
            publications += 1
            if publications == 1:
                current_offering = 'current'
                raise failure
            stop.set()
        api.publish_hello = AsyncMock(side_effect=publish)
        api.retire = AsyncMock()
        api.can_refresh_hello = lambda actual: actual is failure
        waits = []

        async def observe_wait(seconds):
            waits.append(seconds)
            return False

        with patch('secs_inference.provider.process.analysis_offering_description', side_effect=lambda: current_offering), \
             patch('provider_core.hello_publisher.HelloPublisher.pause', side_effect=observe_wait):
            await publish_hello_until_stopped(api=api, provider_ref='provider:test',
                policy=HelloPolicy('SECS', 'Test', 60, 1), stop=stop)
        sent = [call.kwargs['analysis_offerings'][0].description for call in api.publish_hello.await_args_list]
        self.assertEqual(sent, ['first', 'current'])
        self.assertEqual(waits, [1])
        self.assertEqual(api.retire.await_count, 2)

    async def test_cancelled_hello_joins_its_original_transport_owner(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            _write_test_certificates(root)
            server_trust = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_trust.load_cert_chain(root / 'server.pem', root / 'server-key.pem')
            trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            trust.load_verify_locations(cafile=root / 'ca.pem')
            received, disconnected = asyncio.Event(), asyncio.Event()

            async def stalled_response(reader, writer):
                try:
                    head = await reader.readuntil(b'\r\n\r\n')
                    length = next(int(line.split(b':', 1)[1]) for line in head.split(b'\r\n')
                                  if line.lower().startswith(b'content-length:'))
                    await reader.readexactly(length)
                    received.set()
                    await reader.read()
                    disconnected.set()
                finally:
                    writer.close()
                    await writer.wait_closed()

            server = await asyncio.start_server(stalled_response, '127.0.0.1', 0, ssl=server_trust)
            transport = HttpTransport(trust=trust, exchange_seconds=10, retirement_seconds=1)
            origin = f'https://localhost:{server.sockets[0].getsockname()[1]}'
            api = ProviderAPI(SigningIdentity(origin, 'credential:fixture', Ed25519PrivateKey.generate()),
                              transport, expected_topology='dev-local')
            # Observe the real call only so a failing assertion can still retire
            # its original owner; request encoding, TLS and cancellation are real.
            api.publish_hello = AsyncMock(wraps=api.publish_hello)
            task = asyncio.create_task(publish_hello_until_stopped(
                api=api, provider_ref='provider:test', policy=HelloPolicy('SECS', 'Test', 60, 1),
                stop=asyncio.Event(),
            ))
            try:
                try:
                    await asyncio.wait_for(received.wait(), 3)
                except TimeoutError:
                    if task.done():
                        task.result()
                    raise
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
                self.assertTrue(api.retirement_confirmed)
                await asyncio.wait_for(disconnected.wait(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if api.publish_hello.call_args is not None:
                    owner = api.publish_hello.call_args.kwargs['owner']
                    await api.retire(owner=owner)
                server.close()
                await server.wait_closed()

    def test_retry_and_recovery_have_distinct_safe_messages(self):
        with self.assertLogs('secs_inference.provider.main', level='INFO') as captured:
            _retry_notice('private sentinel')
            _recovered_notice('private sentinel')
        self.assertIn('retrying', captured.output[0])
        self.assertIn('recovered', captured.output[1])
        self.assertNotIn('private sentinel', ' '.join(captured.output))
