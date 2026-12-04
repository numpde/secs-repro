"""Compose SECS science and policy around the shared provider lifecycle."""

import asyncio
import argparse
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
import json
import logging
import os
from pathlib import Path
from secrets import token_hex

from provider_core.api_config import HttpsSettings, api_settings_with_material, https_settings
from provider_core.analysis_calls import AnalysisCalls
from provider_core.diagnostics import failure_evidence, write_stderr
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostic_text import configure_logging
from provider_core.execution import ConditionRecovery, ObservationRecovery
from provider_core.execution_setup import ExecutionSettings
from provider_core.hello_publisher import HelloPublisher, HelloService
from provider_core.interpreter_settings import InterpreterSettings, read_interpreter_endpoints
from provider_core.job_service import HostFailurePolicy, JobOffering, JobService, JobServicePolicy, serve_provider
from provider_core.lifetime import ProviderLifetime
from provider_core.ownership import LiveAttemptLimits
from provider_core.provider_clients import ProviderClients
from provider_core.runner_session import RunnerSession
from provider_core.shared_grants import SharedGrants
from provider_core.startup_file import read_startup_file
from provider_core.uploads import require_store_origin
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from secs_inference.provider.analysis import ANALYSIS_KIND_REF, analysis_offering_description
from secs_inference.provider.config import CONFIG_PATH, ProviderConfig, decode_provider_config, mock_flags
from secs_inference.provider.configuration_error import ConfigurationError
from secs_inference.provider.interpreter_config import INTERPRETER_DIRECTORY, interpreter_policy
from secs_inference.provider.mock_runner_session import MockRunnerSession
from secs_inference.provider.session import SecsSession
from secs_inference.provider.sources import AttemptSources
from secs_inference.provider.worker_model import selected_contribution

_LOG = logging.getLogger(__name__)
LIFETIME_DIRECTORY = Path("/state")
WORKER_SOCKET = Path("/run/secs/worker/worker.sock")


def _retry_notice(*_facts):
    _LOG.warning("Shared Attempt owner is retrying its retained operation; no scientific rerun was requested")


def _recovered_notice(*_facts):
    _LOG.info("Shared Attempt API operation recovered; no scientific rerun was requested")


def _api_recovery_policies(*, exchange_seconds, retirement_seconds, poll_seconds):
    backoff_max_seconds = 30
    initial_delay = min(poll_seconds, backoff_max_seconds)
    next_delay = min(initial_delay * 2, backoff_max_seconds)
    observation_gap = 2 * exchange_seconds + retirement_seconds + 2 * initial_delay

    # The SDK opens this window after the first failed PUT. It bounds retry dispatch;
    # the final exchange and its retirement can finish after the window.
    condition_window = (
        initial_delay + exchange_seconds + retirement_seconds + next_delay + exchange_seconds + initial_delay
    )

    return (
        ObservationRecovery(
            gap_seconds=observation_gap,
            backoff_max_seconds=backoff_max_seconds,
            on_retry=_retry_notice,
            on_recovered=_recovered_notice,
        ),
        ConditionRecovery(
            window_seconds=condition_window,
            backoff_max_seconds=backoff_max_seconds,
            on_retry=_retry_notice,
            on_recovered=_recovered_notice,
        ),
    )


def _read_chat_settings(
    interpretation_seconds: float,
    retirement_seconds: float,
    *,
    proxy_socket: str | None
) -> InterpreterSettings:
    try:
        endpoints = read_interpreter_endpoints(INTERPRETER_DIRECTORY, read_definition=read_startup_file)
    except (ValueError, OSError) as cause:
        # Keep the shared cause private; the operator sees only the selected directory.
        interpreter_directory = str(INTERPRETER_DIRECTORY)

        raise ConfigurationError(t"Cannot configure interpreter endpoints: {interpreter_directory=}") from cause

    return InterpreterSettings.from_config(
        {
            "endpoints": endpoints,
            "transport": {
                "proxy_socket": proxy_socket,
                "retirement_seconds": retirement_seconds,
                "request_bytes": 2097152,
                "response_bytes": 262144,
            },
            "policy": interpreter_policy(timeout_seconds=interpretation_seconds, context_bytes=2097152),
        },
        read_material=read_startup_file,
    )


def _upload_store_settings(execution, api_settings):
    store_origin = require_store_origin(execution.upload_store_origin)
    table = {"exchange_seconds": execution.work_seconds, "retirement_seconds": api_settings.http.retirement_seconds}

    if execution.upload_store_use_private_ca:
        table["ca_file"] = "/run/config/provider/upload-store-ca.crt"

    store_http = https_settings(table, "Upload store", read_startup_file)

    if store_origin == api_settings.identity.origin:
        store_http = replace(store_http, proxy_socket=api_settings.http.proxy_socket)

    return store_http


@dataclass(frozen=True)
class Startup:
    """Admitted inputs shared by the preflight and the original SDK service."""

    config: ProviderConfig
    clients: ProviderClients
    mock_index: bool
    mock_runner: bool
    interpreter_settings: InterpreterSettings | None
    store_http: HttpsSettings | None


def capture_startup(config_path):
    """Read strict startup files without entering API, worker or lifetime scopes."""
    config = decode_provider_config(read_startup_file(config_path, maximum_bytes=65536))
    (mock_index, mock_runner) = mock_flags(os.environ)

    if mock_runner:
        config = replace(
            config,
            hello=replace(
                config.hello,
                mock_runner=True,
                display_name="SECS (mock runner)",
                provider_description="MOCK RUNNER: no model or scientific analysis is run.",
            ),
        )
    elif mock_index:
        config = replace(
            config,
            hello=replace(
                config.hello,
                mock_index=True,
                display_name="SECS (mock index)",
                provider_description="MOCK INDEX: eight starting molecules; not a full scientific search.",
            ),
        )

    grants = SharedGrants(config.shared_project, config.shared_gid)
    (settings, provider_ref, publication) = api_settings_with_material(config.api, read_startup_file)
    settings = replace(settings, http=replace(settings.http, proxy_socket=str(grants.proxy_socket)))

    clients = ProviderClients(
        settings,
        publication,
        grants.endpoint(settings.identity.origin, provider_ref),
        delivery_exchange_seconds=config.delivery_exchange_seconds,
        delivery_retirement_seconds=settings.http.retirement_seconds,
    )

    interpreter_settings = None
    store_http = None

    if (config.execution is not None) and (not mock_runner):
        interpreter_settings = _read_chat_settings(
            config.interpretation_seconds,
            settings.http.retirement_seconds,
            proxy_socket=settings.http.proxy_socket
        )

        store_http = _upload_store_settings(config.execution, settings)

    return Startup(config, clients, mock_index, mock_runner, interpreter_settings, store_http)


async def run_provider(startup: Startup, *, load_reporting: Callable[[], ReportingSettings]) -> None:
    (config, clients) = (startup.config, startup.clients)
    (settings, provider_ref) = (clients.settings, clients.provider_ref)
    (mock_index, mock_runner) = (startup.mock_index, startup.mock_runner)
    (interpreter_settings, store_http) = (startup.interpreter_settings, startup.store_http)
    diagnostic_secrets = () if interpreter_settings is None else interpreter_settings.diagnostic_secrets
    prose_services = () if interpreter_settings is None else interpreter_settings.services
    hello_retry_seconds = min(config.hello.retry_initial_seconds, 300)

    def load_startup_reporting():
        return config.reporting

    def new_hello_retry_policy(api):
        def retry(cause):
            nonlocal hello_retry_seconds

            if not api.can_refresh_hello(cause):
                raise cause

            delay = hello_retry_seconds
            hello_retry_seconds = min(hello_retry_seconds * 2, 300)

            _LOG.warning(
                "Provider hello unavailable; requesting a fresh offering publication (HTTP %s; request %s)",
                cause.status,
                cause.request_id,
            )

            return delay

        return retry

    def hello_accepted(_receipt):
        nonlocal hello_retry_seconds
        hello_retry_seconds = min(config.hello.retry_initial_seconds, 300)

        _LOG.info("Provider hello published")

    offering_description = analysis_offering_description()

    if mock_runner:
        offering_description = "MOCK RUNNER: returns a mock result without running a model or scientific analysis."
    elif mock_index:
        offering_description = (
            "MOCK INDEX: starts from eight demonstration molecules. Results do not represent a full candidate search."
        )

    announcement = AnalysisOffering(ANALYSIS_KIND_REF, offering_description)

    @asynccontextmanager
    async def resources():
        if config.execution is None:
            yield None

            return

        execution = config.execution

        execution_settings = ExecutionSettings(
            {
                "backend": "process",
                "host": {
                    "input_bytes": 2097152,
                    "result_bytes": 2097152,
                    "state_values": 1,
                    "progress_records": 1,
                    "initialization_seconds": execution.worker_startup_seconds,
                    "retirement_seconds": 10,
                },
                "operation_policy": {
                    "queue_stop_request_seconds": execution.work_seconds,
                    "execution_stop_request_seconds": execution.work_seconds,
                    "cleanup_overdue_flag_seconds": 10,
                    "reject_encoded_input_over_bytes": 2097152,
                    "reject_encoded_result_over_bytes": 2097152,
                },
                "resource_requirement": [],
            }
        )

        session = RunnerSession.from_config(
            {
                "socket": str(WORKER_SOCKET),
                "lease_file": str(WORKER_SOCKET.parent / ".owner-session.lock"),
                "role": "secs",
                "startup_seconds": execution.worker_startup_seconds,
                "retirement_seconds": 10,
            }
        )

        try:
            host = execution_settings.create_host(process_session=session, load_reporting=load_startup_reporting)
        except BaseException as original:
            try:
                session.close()
            except BaseException as cleanup:
                raise BaseExceptionGroup(
                    "Scientific host construction and session disposal failed",
                    [original, cleanup]
                ) from None

            raise

        async with host:
            (contribution_type, constructor) = selected_contribution(mock_index=mock_index, mock_runner=mock_runner)

            contribution = await execution_settings.start_contribution(
                host=host,
                contribution_type=contribution_type,
                constructor=constructor,
                startup={},
            )

            yield (host, contribution, execution_settings.operation_policy)

    def new_service(started, *, stopping):
        if config.execution is None:
            api = clients.new_api()

            publisher = HelloPublisher(
                api,
                provider_ref=provider_ref,
                display_name=config.hello.display_name,
                description=config.hello.provider_description,
                offerings=lambda: (announcement,),
                stopping=stopping,
                retry_policy=new_hello_retry_policy(api),
                on_accepted=hello_accepted,
            )

            return HelloService(
                publisher,
                config.hello.publication_interval_seconds,
                config.hello.publication_interval_seconds
            )

        execution = config.execution
        (host, contribution, operation_policy) = started
        science_stopping = asyncio.Event()

        def new_calls(*, reporting):
            return AnalysisCalls(
                host=host,
                contribution=contribution,
                operation_policy=operation_policy,
                reporting=reporting
            )

        if mock_runner:

            def new_session():
                return MockRunnerSession(
                    new_calls=new_calls,
                    work_seconds=execution.work_seconds,
                    load_reporting=load_reporting
                )
        else:
            # Native close shares the fixed expiry; the session allowance is
            # graceful headroom here, not another per-phase RPC timeout.
            source_retirement_seconds = (
                host.reader_retirement_seconds
                + settings.http.retirement_seconds
                + store_http.retirement_seconds
                + host.session.retirement_seconds
            )

            def new_sources(job_ref):
                return AttemptSources(
                    job_ref=job_ref,
                    api=clients.new_api(),
                    store=store_http.new_transport(),
                    store_origin=execution.upload_store_origin,
                    max_upload_bytes=execution.max_upload_bytes,
                    max_total_bytes=execution.max_total_bytes,
                    retirement_seconds=source_retirement_seconds,
                    stopping=science_stopping,
                )

            def new_session():
                return SecsSession(
                    new_calls=new_calls,
                    new_sources=new_sources,
                    interpreter_settings=interpreter_settings,
                    work_seconds=execution.work_seconds,
                    interpretation_seconds=config.interpretation_seconds,
                    mock_index=mock_index,
                    load_reporting=load_reporting,
                )

        (observation_recovery, condition_recovery) = _api_recovery_policies(
            exchange_seconds=settings.http.exchange_seconds,
            retirement_seconds=settings.http.retirement_seconds,
            poll_seconds=execution.poll_seconds,
        )

        return JobService(
            provider_ref=provider_ref,
            offerings=(
                JobOffering(
                    announcement=announcement,
                    host=host,
                    consumer_id="secs",
                    generation=token_hex(16),
                    new_session=new_session,
                ),
            ),
            host_failure_policy=HostFailurePolicy.STOP,
            limits=LiveAttemptLimits(
                maximum_attempts=1,
                maximum_control_bytes=131072,
                maximum_pending_terminal_bytes=2097152
            ),
            maximum_preparations=1,
            display_name=config.hello.display_name,
            description=config.hello.provider_description,
            policy=JobServicePolicy(
                feed_seconds=execution.poll_seconds,
                hello_seconds=config.hello.publication_interval_seconds,
                observation_seconds=execution.poll_seconds,
                drain_retry_seconds=execution.poll_seconds,
                settle_seconds=10,
            ),
            new_api=clients.new_api,
            new_delivery=clients.new_delivery,
            stopping=stopping,
            execution_stopping=science_stopping,
            diagnostic_secrets=diagnostic_secrets,
            allowed_job_states=frozenset({"open", "closed"}),
            load_reporting=load_startup_reporting,
            delivery_retry_initial_seconds=config.delivery_retry_initial_seconds,
            delivery_retry_max_seconds=config.delivery_retry_max_seconds,
            observation_recovery=observation_recovery,
            condition_recovery=condition_recovery,
            new_hello_retry_policy=new_hello_retry_policy,
            on_hello_accepted=hello_accepted,
            pre_start_delay_seconds=(
                None if not prose_services else lambda: min(
                    service.retry_seconds
                    for service in prose_services
                )
            ),
        )

    await serve_provider(
        lifetime=ProviderLifetime(LIFETIME_DIRECTORY),
        resources=resources(),
        new_service=new_service,
        diagnostic_secrets=diagnostic_secrets,
        load_reporting=load_startup_reporting,
    )


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--check-config", action="store_true")
    arguments = parser.parse_args(arguments)

    startup = None

    try:
        startup = capture_startup(arguments.config)

        configure_logging(
            startup.config.reporting.logging_level_name,
            namespaces=startup.config.reporting.logging_namespaces
        )

        if not arguments.check_config:
            asyncio.run(run_provider(startup, load_reporting=partial(ReportingSettings.load, arguments.config)))
    except BaseException as cause:
        try:
            reporting = ReportingSettings.emergency() if startup is None else startup.config.reporting

            diagnostic_secrets = (
                ()
                if (startup is None) or (startup.interpreter_settings is None)
                else startup.interpreter_settings.diagnostic_secrets
            )

            if startup is None:
                configure_logging(reporting.logging_level_name, namespaces=reporting.logging_namespaces)

            write_stderr(
                json
                .dumps(
                    {
                        "operation": "run SECS provider",
                        "reporting_policy": "emergency_public" if startup is None else "configured",
                        "failure": failure_evidence(cause, secrets=diagnostic_secrets, reporting=reporting),
                    }
                )
                .encode()
            )
        except BaseException as reporting:
            retained = BaseExceptionGroup("SECS operation and diagnostic output failed", (cause, reporting))

            raise SystemExit(1) from retained

        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
