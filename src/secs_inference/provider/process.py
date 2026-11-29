"""Refresh the SECS offering through its independent shared API owner."""

import asyncio
import logging

from provider_core.hello_publisher import HelloPublisher
from provider_core.failure_collection import FailureCollector
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from secs_inference.provider.analysis import ANALYSIS_KIND_REF, analysis_offering_description


_LOG = logging.getLogger(__name__)


async def wait_until_stopped(stop, seconds):
    deadline = asyncio.timeout(seconds)
    try:
        async with deadline:
            await stop.wait()
    except TimeoutError:
        if not deadline.expired():
            raise


async def publish_hello_until_stopped(*, api, provider_ref, policy, stop):
    """Supply the SECS presentation and retry policy to the SDK publisher."""
    retry_seconds = min(policy.retry_initial_seconds, 300)

    def offerings():
        offering = analysis_offering_description()
        if policy.mock_runner:
            offering = "MOCK RUNNER: returns a mock result without running a model or scientific analysis."
        elif policy.mock_index:
            offering = "MOCK INDEX: starts from eight demonstration molecules. Results do not represent a full candidate search."
        return (AnalysisOffering(ANALYSIS_KIND_REF, offering),)

    def retry(cause):
        nonlocal retry_seconds
        if not api.can_refresh_hello(cause):
            raise cause
        delay = retry_seconds
        retry_seconds = min(retry_seconds * 2, 300)
        _LOG.warning("Provider hello unavailable; requesting a fresh offering publication (HTTP %s; request %s)",
                     cause.status, cause.request_id)
        return delay

    def accepted(_receipt):
        nonlocal retry_seconds
        retry_seconds = min(policy.retry_initial_seconds, 300)
        _LOG.info("Provider hello published")

    publisher = HelloPublisher(
        api, provider_ref=provider_ref, display_name=policy.display_name,
        description=policy.provider_description, offerings=offerings, stopping=stop,
        retry_policy=retry, on_accepted=accepted,
    )
    failures = FailureCollector(message="Hello publication and retirement failed")
    with failures.capture():
        await publisher.run(refresh_seconds=policy.publication_interval_seconds,
                            poll_seconds=policy.publication_interval_seconds)
    with failures.capture():
        await publisher.retire()
    failures.raise_if_any()
