# SECS, repackaged

SECS deployed as an NMR API provider.

[Documentation, attribution, and license](https://numpde.github.io/secs-repro/).

The provider uses the shared [provider-core SDK](https://github.com/numpde/nmr-provider-tools/tree/main/packages/provider-core)
for Attempt control, verified transfers, source-cache validity, typed scientific calls,
native supervision, Hello publication and durable delivery. SECS retains scientific
selection, preparation and interpretation policy.
Each named deployment keeps its shared socket grant in
`config/deployments/<name>/provider.toml` under `[shared]`: set the project name
and socket group ID to the values used by the shared services. These select the
API proxy and outbox volumes. The same file selects that provider's API identity.
The grant values are nonsecret. Select direct runtime credentials with the optional
absolute `RUNTIME_CREDENTIALS_DIRECTORY` in that deployment's `deployment.env`,
alongside its image pins and host data paths. Local `secs-fw-a` uses
`/home/ra/.local/share/nmr/credentials/nmr.localhost/dev-local/secs-fw-a`.
That directory contains `credential.json` and the ordered endpoint TOMLs and
sibling keys under `interpreters/provider/openai-chat-completions.d/`. Ancestors
are operator-owned `0700`; the mounted endpoint directory is operator-owned
with its mapped runtime group and mode `0750`. Files belong to the mapped runtime
UID with mode `0400`. Provision the directory once; ordinary startup never stages keys.
The signing installer uses the selected image and actual UID mapping and refuses
different existing bytes. Startup binds the signer and selected endpoint directory
read-only and checks them through the SDK before changing
deployment state; it never copies into a selected direct directory or falls back if
that directory is missing or invalid. Issuer originals and old runtime files remain.
For deployments not yet selecting this directory, the older
`secrets/deployments/<name>` installation and per-start runtime-copy path remain.
This is a migration boundary for those saved deployments.
Use `make provider/credential/install DEPLOYMENT=<name> SOURCE=/absolute/path/to/credential`
for an explicit signing-credential installation. Rotation requires a newly issued
credential, explicit installation and bind recreation, then a signed check; review
pending outbox dependence before retiring the old credential. Startup does not rotate keys.
For an existing v4 deployment, move its interpreter URL, model, reasoning effort
and optional CA selection to `00-primary.toml` in that provider's installed
endpoint directory, based on `config/interpreter.d/00-primary.toml.example`.
The endpoint references `00-primary.key` as a sibling filename. Optional CA
certificates also stay beside their endpoint TOML. Set `schema_id` to
`secs.provider.config.v5`, move the interpretation
timeout to `[interpreter].timeout_seconds`, and remove the old interpreter fields
and `max_turns` from `[execution]`. Install the existing key with the endpoint
directory; the legacy single-key installer is not used for direct directories.
For initial provisioning, the credential owner installs the reviewed endpoint
TOML, its referenced key and optional CA as regular files into this directory.
Use the provider's actual mapped host UID/GID (from the selected engine's
`linux-idmap` result) for those files and mode `0400`. Keep the endpoint directory
owned by the operator, set its group to that mapped GID and mode `0750`, and keep
its ancestors mode `0700`. The provider does not own a second credential installer
or copy these files on startup. These common-store inputs are already installed
on fw and ProArt; do not substitute keys from another provider or API profile.
Additional endpoint files are tried in filename order. Perform this configuration
migration before updating the deployment. Hello-only and mock-runner deployments
do not require interpreter endpoint files or keys.
The direct-credential preflight checks the SDK's file ownership, mode and size rules.
The update preflight checks that endpoint files and selected keys exist, but the
new provider validates model URLs, key contents and TLS trust when it starts,
after the old deployment has drained. Check those settings before an update.
The launcher borrows the independently managed API proxy and outbox sockets.
`network.toml` separately controls interpreter and upload-store egress.
The public dependency declarations select provider-core 0.12.0,
nmr-diagnostics 0.1.1 and nmr-input 0.2.3 on Python 3.14. The API and native
environments use separate locks; the native environment omits API-only extras.
The SDK includes a bounded structured diagnostic beside the existing failure
code and message. Authorized API readback requests it with
`include_diagnostic=true`; this requires the corresponding API update.
Python 3.14 support covers the CPU route. The retained GPU profile and lock
still select Python 3.12 and require a separate migration before they can build
with the new shared base. GPU builds and deployments are outside this update.
The scientific image retains its own dependency pins. This provider runtime change
requires rebuilding both API and scientific images for an eventual update through
the existing `UPDATE_WORKER=cpu` path.
The SDK keeps one analysis across inspection, correction and preparation, and
releases each result before the next call. A failed native host stops the provider;
the deployment supervisor owns restarting it. SIGTERM stops new admission and
lets already acknowledged work and selected reports settle before shutdown.
The SDK captures interpreter endpoint material at startup and settles each conversation before its source resources close.
The source-reading worker runs with the SDK's `--source-cache` profile. Acquisition
credentials remain API-side; bounded chunks cross private IPC and source file
and directory descriptors remain in the native worker. The API container has
no source-cache mount. Mock-runner mode does not enable this profile.
With the supplied limits, the worker's 576 MiB temporary-filesystem cap covers
256 MiB of retained sources, one 256 MiB parser scope and 64 MiB of native/work
headroom. This cap counts against the 64 GiB worker memory limit; it does not
reserve memory or partition storage. This allowance is an operating policy;
storage exhaustion remains an operational failure. Larger source or reader
limits need a corresponding deployment-capacity review.
Deployment preflight checks the selected images' upload and reader allowances
against the actual scratch mount and worker memory limit before changing grants,
image pins or services. Failures retain operator diagnostics privately. This
checks declared storage needs, not model memory peaks or available host RAM.

Source copies have a fixed deadline of `execution.work_seconds` (1800 seconds by
default), set once for each acknowledged Attempt before acquisition. Reads and
membership refreshes never extend it. The SDK begins graceful retirement early,
reserving reader, API and store settlement plus a native-close allowance. This is
headroom, not a second per-phase timeout. The independent runner enforces native
retirement before the fixed deadline even if the provider is stopped or dead.
A blocked reader sacrifices the single warm host; normal source close preserves
it. Missed deadlines and uncertain cleanup remain operational failures.
The qualified Linux x86-64 profile permits shared-FD threads and refuses process
creation. Initialization and scientific dependencies must remain compatible with
that profile. Runner or host failure still requires an external runtime/storage
lifetime owner; this update does not certify deployment expiry in those cases.

The old persistent source volume is no longer mounted or initialized. Updating
does not delete its existing contents; inspect and retire any retained data
separately after confirming the old deployment is drained. The deployed Compose
role name `sources-init` remains for inventory continuity, but now initializes
only session-directory ownership before `session-init` creates its lock.
SECS owns the prompt in `provider/prompts/interpreter.md` and the explicit limits
in `provider/interpreter_policy.toml`, relative to `src/secs_inference`.
Select a shared package cache with `WHEELHOUSE=/path/to/wheelhouse` for dependency
acquisition and image builds. Unattended commands require an explicit path;
interactive commands can prompt. Builds stage the locked inputs and install offline.
Dependency declarations live in `builds/<profile>/pyproject.toml`, with complete
remote-origin selections in `wheelhouse.lock`. Profiles are `provider`, `native`,
`packages-cpu` and `packages-gpu`. The independent Wheelhouse release is pinned
in `builds/wheelhouse-release.json`, following ChefNMR2's build workflow.

After changing a dependency declaration, run `make wheelhouse/prepare` for its
exact-wheel prerequisites, then `make wheelhouse/lock`, both with `PROFILE`,
`WHEELHOUSE`, `DOCKER_CONTEXT` and `NETWORK_INTERFACE`. Review and commit the
new lock. `make wheelhouse/acquire` fills only missing locked wheels;
`make wheelhouse/check` checks them offline. Image builds require the prepared
pool and generate disposable hashed installation requirements from that lock.
ANTLR 4.9.3 uses ChefNMR2's pinned, published wheel instead of an image-time
source build.

Docker-using Make targets take `DOCKER_CONTEXT=<local-context>` or prompt from
the available local Unix-socket contexts in a terminal. There is no implicit
default, and remote contexts are rejected. Make resolves the selected socket
once and pins that endpoint across nested commands and cleanup; it does not
change Docker's global current context. Select a local Unix-socket context for
each Docker-using Make command with `DOCKER_CONTEXT=<local-context>`. Direct
Docker CLI commands should use `--context <local-context>`.
Initialize a named CPU deployment with `TARGET=cpu`, then build and select the
CPU packages image. The retained GPU selection requires the separate Python
3.14 migration described above before use.
For deployment checks, `make provider/deployment/init DEPLOYMENT=<name> TARGET=cpu
USE_MOCK_INDEX=yes` selects a real model with an eight-molecule starting index.
Its advertised offering and results identify the limited index; it does not
represent a full scientific search. Omitting the flag selects the full index.
Alternatively, initialize with `TARGET=cpu USE_MOCK_RUNNER=yes` to return a
clearly marked mock result without an interpreter, model, or candidate files.
The mock runner and mock index cannot be selected together.
The mock runner is selected during initialization. For a deployment initialized
with a full CPU worker, pass `USE_MOCK_INDEX=yes` to `provider/deployment/config`
or `provider/deployment/up` to select the limited index for that invocation.
Omitting the flag uses the saved worker configuration. Stop a running deployment
before starting it with a different selection.
For a deployment initialized before this option was added, create the private
settings file once with `cp --no-clobber config/worker.mock-index.toml.example
config/deployments/<name>/worker.mock-index.toml`, then set its mode to `0600`.
Mock modes can consume Jobs already queued for the selected provider, even after
its mock offering is advertised. A separate test provider principal or disposable
API isolates those Jobs; a separate credential for the same principal does not.
For example, initialize `localhost` with the CPU worker and use
`make provider/deployment/up DEPLOYMENT=localhost USE_MOCK_INDEX=yes DOCKER_CONTEXT=<local-context>`
when the limited index is wanted. Initialize `localhost-mock` with
`TARGET=cpu USE_MOCK_RUNNER=yes` and install its own mock-provider credential.
The CPU candidate index can be built with `make candidates TARGET=cpu DOCKER_CONTEXT=<local-context>`;
the existing index and its evidence are never replaced by that command.

Networked acquisition requires `NETWORK_INTERFACE=<device>` or
`NETWORK_INTERFACE=system`, supplied on the make command line or in the
environment. Without a selection, an interactive terminal offers a choice;
noninteractive acquisition fails. The device choice routes cooperating HTTP(S)
clients through the SDK proxy, which binds DNS and TCP to that device. This is
not a firewall for clients that bypass the proxy. `system` uses normal routing.
Offline operations do not ask, and Docker base-image pulls use the daemon's
default route. Git commands and provider API traffic use their normal routes;
wheel and GitHub release asset downloads use the selected acquisition route.

`make provider/deployment/down DEPLOYMENT=<name> DOCKER_CONTEXT=<local-context>` stops
admission and waits for work and selected reports before stopping the scientific
worker. It may wait indefinitely while delivery is unavailable; interruption
leaves shutdown unconfirmed.

Update a named deployment with
`make provider/deployment/update DEPLOYMENT=<name> WHEELHOUSE=<directory> DOCKER_CONTEXT=<local-context>`.
It builds the CPU provider, validates the exact image, checks the saved plan,
then drains the deployment, updates its private immutable provider image pin,
and starts it from the saved configuration. Worker settings and durable state
are retained; services may be recreated. A failed drain leaves the old pin in
place. A pin or startup failure reports the observed partial state for status
and log inspection. Ordinary `up` remains a no-build operation using the saved
image pins.

Successful image builds, tests, and deployment updates retire obsolete owned
provider and package images. Nested builds defer retirement while their caller
holds the checkout lock; the caller retries after releasing the checkout lock.
Run `make packages/images/retire DOCKER_CONTEXT=<local-context>` to retry separately.
Retirement preserves saved deployment pins, all container images, current input
tags, retained build receipts, other aliases and digest references. Superseded
images are eligible immediately; creation time does not establish a consumer.
A standalone image ID is not reserved across later builds: retain it with a
deployment pin or an intentional additional tag. This maintenance assumes one
canonical checkout per engine; other checkouts and direct Docker operations do
not share its lock. It does not remove volumes or wheelhouses. Build cache is
managed separately by the selected engine's cache GC policy.

Build and acquisition stages are removed after their local readers or owned
workers have retired. If interruption leaves retirement unconfirmed, the
reported stage is retained for inspection; a Docker client exit alone does
not establish that an interrupted stream has stopped reading its inputs.

Before switching a legacy deployment, drain its obligations under the old runtime
and preserve its evidence. Before starting this volume-backed deployment, move
the stopped deployment's old `state`, `sources`, and `socket` directories out of
its runtime directory; startup refuses to silently leave those owners behind.
[Legacy recovery instructions](notes/005_closed_attempt_archival.txt) apply to
the old runtime. Provider lifetime, source files, worker IPC and API routing use
Docker-managed volumes; the shared API route and delivery queue remain separately owned.

GPU migration reference: [device selection and host checks](notes/004_provider_execution.txt).

[Terminal outcome policy](src/secs_inference/provider/outcomes.py).

## Scientific input package

`src/nmr_input/` owns source access, format discovery, source-bound selections,
and spectrum decoding. It is temporarily installed by this repository's
`secs-inference` distribution so it can be extracted as a standalone package.
It has no dependency on SECS or its model runtime.

```python
from nmr_input.access import SourceAccess
from nmr_input.refs import SourceRef
from nmr_input.session import InputSession

session = InputSession()
access = SourceAccess({"sample": source_bytes}, scratch_directory)
facts = session.discover(access, "inspection:1", SourceRef("sample"))
# Select a representation from facts using its scientific metadata.
resolved = session.resolve(access, "inspection:1", selected_id)
decoded = resolved.decode(scratch_directory, processing="as_stored")
ppm, intensities = decoded.spectrum.ppm, decoded.spectrum.intensities
```

Source references identify supplied bytes and optional ZIP members. Discovery
reports spectra, FIDs, structures, peak tables, relationships, and localized
issues. A session binds each selection to its context and source digests.
Decoding returns the source grid and intensities, with `from_fid` and `magnitude`
processing facts. Use `auto` for supported FIDs and `as_stored` for processed
spectra, including saved NMRium shifts. The dense decoders support 1D data;
discovery also describes representations they cannot decode.

`secs_inference.provider.input_adapter` applies formula evidence and SECS's
1D proton policy, then `secs_inference.spectra.secs` prepares the model grid.
`make test/input/core` exercises the input package without a model cache;
`make test/input` also checks its scientific-worker integration.
