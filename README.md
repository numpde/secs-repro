# SECS, repackaged

SECS deployed as an NMR API provider.

[Documentation, attribution, and license](https://numpde.github.io/secs-repro/).

The provider uses the shared [provider-core SDK](https://github.com/numpde/nmr-provider-tools/tree/main/packages/provider-core)
for Attempt control, verified transfers, source-cache validity, typed scientific calls,
native supervision, Hello publication and durable delivery. SECS retains scientific
selection, preparation and interpretation policy.
The deployment workflow now follows Chef/Mol: checked-in Compose and explicit
`make config`, `up`, `down`, `status` and `logs`, with `DEPLOYMENT=<name>` and
`DOCKER_CONTEXT=<local-context>`. CPU execution uses `deployments/localhost/config/provider.toml`, including both mock selections.
Hello-only uses `deployments/localhost-hello/config/provider.toml`. The CPU provider mounts
the selected directory read-only at `/config`. The GPU deployment uses its own
`deployments/nmr-dapp32-com/config/provider.toml`. Static overlays declare the actual image,
shared API sockets, egress and native grants. There is no deployment.env selector,
service generator, secret copier, automatic ACL grant or saved-pin update.

The same provider TOML requires canonical `[logging]` and `[diagnostics]` tables.
For CPU deployments, atomically replacing `provider.toml` inside the mounted
directory lets a new Session read the updated reporting settings. Each Session
keeps its snapshot. Changes to startup settings take effect on provider
recreation. The GPU deployment's individual file mount requires recreation
after atomic replacement.

Runtime credentials come directly from
`~/.local/share/nmr/credentials/<api-hostname>/<profile>/<provider>/` on the
selected Docker host. The provider receives only its own `credential.json` and,
when interpretation is used, its ordered
`interpreters/provider/openai-chat-completions.d/` directory. Endpoint TOMLs name
sibling keys and optional CA files; numeric prefixes retain endpoint order.
The SDK reads the exact read-only mounts under runtime UID 1000. Operator-owned
parents remain private; installed secret leaves must map to that UID and use
0400/0600.
The mounted endpoint directory must also be traversable/readable by that runtime
identity: operator owner, mapped runtime group and mode 0750, with private 0700
ancestors. These directory grants do not relax the secret leaves' strict modes.
Initial installation and rotation belong to the credential owner,
not ordinary startup. Register a new credential reference, drain with `make down`,
install atomically, recreate with `make up`, verify signed acceptance and review
pending outbox dependencies before revoking the old credential.

Up admits declared source capacity in the selected API/native images, checks
checkout/project ownership and strict startup files before requesting provider
retirement, then requires a clean SDK exit before changing workers. The
worker check uses its actual mounted TOML/device and the same constructor as
science startup, without calling model initialization. It also reads the small
checkpoint manifest and MolFormer lock through the SDK; this does not load or
qualify model/index bytes. The SDK requires public startup files to be owned by
container root or the runtime UID, readable to that UID and not writable by
group/others. Install the reviewed public TOMLs, CA certificates, MolFormer lock
and checkpoint manifest as 0644; a collaborative checkout's 0664 files fail admission. Up does not
change permissions. Signing and interpreter keys keep their private modes.
The shared checkout-directory lease excludes image builds, retirement and other lifecycle
changes. Stop has no artificial kill deadline. Failure after drain is retained
as uncertain replacement, with no invented rollback. Use one canonical checkout
per project on each engine. Status and logs do not imply accepted Hello or Job
success.

On 2026-12-02, revision `b997e98` was deployed with `localhost-mock-index`
on fw's rootless `science` engine, using nmr-input 0.2.5 and provider-core 0.12.3.
All 80 input and 70 provider checks passed. The API accepted a fresh signed Hello
for `SECS (mock index)` at 19:40:07 UTC; both final containers had zero restarts.
Provider credential mounts are read-only; the worker receives no credentials or
GPU grants. Scientific package versions were unchanged.

The rollout initially selected `localhost`, which requires the full candidate
index and failed because that data is absent locally. After the native worker
retired with exit code 0, the stopped containers were replaced through the
maintained `localhost-mock-index` deployment. The original volumes were retained.
Failure and recovery evidence are in
`tmp/20261202-194128-764138_deployment/deployment.json`.

Earlier qualification covered isolated real-model search, durable handoff,
offline termination and shared acquisition. This dependency update did not
repeat those model checks or submit live API Jobs. Full candidate-index
qualification remains open. Model assets, credentials and ProArt services are
preserved. The ProArt CUDA selection remains configuration only; no CUDA build,
probe or deployment was performed. Deferred responsibilities are recorded in
note 009.

The public dependency declarations select provider-core 0.12.6,
nmr-diagnostics 0.1.1 and nmr-input 0.2.5 on Python 3.14. The API and native
environments use separate locks; the native environment omits API-only extras.
The SDK includes a bounded structured diagnostic beside the existing failure
code and message. Authorized API readback requests it with
`include_diagnostic=true`; this requires the corresponding API update.
Python 3.14 support covers the CPU route. The retained GPU profile and lock
still select Python 3.12 and require a separate migration before they can build
with the new shared base. GPU builds and deployments are outside this update.
The scientific image retains its own dependency pins. This provider runtime change
requires rebuilding both API and scientific images before using `make up` with
the selected named deployment.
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

The old persistent source volume is not mounted. Its existing contents and
retained initializer containers remain untouched. New empty session volumes
receive their private directory and lease from the image, as in Chef/Mol;
there are no sources-init/session-init services or startup ownership repairs.
Worker configuration is read directly by the original native constructor.
Replacing it requires an explicit clean recreation; no container-wide copied
configuration is claimed across later native-child replacements.
SECS owns the prompt in `provider/prompts/interpreter.md`, relative to
`src/secs_inference`. Interpreter policy and transport limits live in
`[interpreter.policy]` and `[interpreter.transport]` in the same captured provider
TOML. The shared route supplies the proxy socket.
Schema v6 also requires the execution allowances in that TOML, including upload
request count, recovery attempts and retry delays. Recovery attempts include the
first operation and remain bounded by the source lifetime and upload budgets.
Select a shared package cache with `WHEELHOUSE=/path/to/wheelhouse` for dependency
acquisition and image builds. Unattended commands require an explicit path;
interactive commands can prompt. Builds stage the locked inputs and install offline.
`compose/images.yaml` owns the image targets and references each dependency
project and complete `wheelhouse.lock`. CPU and GPU workers include the native
SDK in that same environment. The `input-test` group selects a separate complete
API/science test environment; no second lock is installed over a worker image.
The stdlib-only checkpoint tool uses its declared immutable Python base without
an empty package project. The independent Wheelhouse release is pinned in
`builds/wheelhouse-release.json`.
Check its installed command without loading model data with
`make test PROFILE=checkpoint TEST_SUITE=checkpoint-imports DOCKER_CONTEXT=science`.

After changing intent, run `make packages/prepare` and `make packages/lock` with
`PROFILE`, `WHEELHOUSE`, `DOCKER_CONTEXT` and `NETWORK_INTERFACE`. For review,
use `packages/stage`, then `packages/apply STAGE=<dated-run>` for the exact
selected bytes. `packages/acquire` fills missing locked wheels and
`packages/check` verifies them offline. `make build` selects the same declared
profile and common build transaction. Hashed installation requirements are
derived inside its retained build context.
ANTLR 4.9.3 uses ChefNMR2's pinned, published wheel instead of an image-time
source build.

Acquire declared immutable images with `make images/acquire` before offline
package checks or builds. Frontend reference preparation uses
`make fixtures/frontend-reference/prepare NETWORK_INTERFACE=<route>` to fetch
the exact public Git commit and install its npm lock in an owned worker.
Then `make build PROFILE=frontend-reference` consumes that successful prepared
source/npm output and its scientific producer identities. It does not read a
sibling checkout or fetch during the offline image build. Reference generation
still uses `fixtures/frontend-reference/write` and `fixtures/input/write`.

Docker-using Make targets take `DOCKER_CONTEXT=<local-context>` or prompt from
the available local Unix-socket contexts in a terminal. There is no implicit
default, and remote contexts are rejected. Make resolves the selected socket
once and pins that endpoint across nested commands and cleanup; it does not
change Docker's global current context. Select a local Unix-socket context for
each Docker-using Make command with `DOCKER_CONTEXT=<local-context>`. Direct
Docker CLI commands should use `--context <local-context>`.
Named source compositions are `localhost` (full CPU), `localhost-mock-index`
(real CPU model with eight starting molecules), `localhost-mock-runner` (marked
model-less SDK exercise), `localhost-hello` (publication only) and
`nmr-dapp32-com` (the retained ProArt selection). For example:

```sh
make config DEPLOYMENT=localhost-mock-index DOCKER_CONTEXT=science
make up DEPLOYMENT=localhost-mock-index DOCKER_CONTEXT=science
```

The four local modes deliberately share the existing provider principal and
`secs-localhost` project/lifetime. Select only one, and drain before switching
modes. Mock offerings/results remain explicitly marked. They can consume Jobs
already queued for that principal; a separate credential does not isolate them.
Full CPU execution still needs the complete candidate index; MockIndex does not.
Hello-only and mock-runner modes receive no interpreter keys or model assets.
The candidate builder remains `make candidates PROFILE=packages-cpu`; it does not overwrite
an existing index or its evidence.

Networked acquisition requires `NETWORK_INTERFACE=<device>` or
`NETWORK_INTERFACE=system`, supplied on the make command line or in the
environment. Without a selection, an interactive terminal offers a choice;
noninteractive acquisition fails. The device choice routes cooperating HTTP(S)
clients through the SDK proxy, which binds DNS and TCP to that device. This is
not a firewall for clients that bypass the proxy. `system` uses normal routing.
Offline operations do not ask. Source, tool, base-image and declared artifact
acquisition use the selected route; provider API traffic retains its configured
shared transport.

`make down DEPLOYMENT=<name> DOCKER_CONTEXT=<local-context>` asks the original
provider to retire before removing dependent services. Delivery can keep this
waiting indefinitely; interruption leaves retirement unconfirmed. State volumes
are retained. Build declared API/scientific roles explicitly with
`make build PROFILE=<role> WHEELHOUSE=<directory> DOCKER_CONTEXT=<context>`,
then use `make up`; deployment never builds or pulls.

`make images/retire DOCKER_CONTEXT=<context>` runs the shared retirement owner.
It preserves current selected build outputs, unfinished work, active borrowers,
container images, other aliases and digest references. A completed historical
record does not permanently reserve an image. Retirement removes neither
volumes nor wheel pools. Engine build-cache GC is separate.

Image builds and Wheelhouse operations retain their captured inputs, private
logs and actual output receipts together in UTC date-first directories under
`tmp/`. Receipts identify exact image IDs, tool responses or published lock bytes.
Profile discovery reads `compose/images.yaml`; test suite discovery uses
`compose/test.yml`. Neither has a second Make/Python profile roster. Build records describe the original IDs
and tags; a completed record does not permanently reserve its Docker image.

Cleanup protects unfinished runs, the latest successful output for each
operation, engine and profile, and their transitive dependencies. Older
unprotected captures expire after seven days and complete run folders after
thirty days. Run `make tmp/clean` explicitly, or install this checkout's daily
user timer with `make tmp/timer/install`. Older layouts remain outside this
cleanup's deletion authority pending their migration.

The two provider E2E targets retain test status, image IDs, selected model-input
identities and logs in dated test runs. Their records become terminal only after
the target's CID cleanup confirms that every started container has retired.

Image builds and Wheelhouse operations publish a failed record only after the
existing engine owner establishes retirement. If interruption leaves retirement unconfirmed,
the complete unfinished run remains protected; a Docker client exit alone does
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
`make test PROFILE=input-test TEST_SUITE=input` checks installed reader/model
selection and API handoff. The standalone nmr-input repository owns decoder-only
checks. Select other declared suites with `TEST_SUITE`, `TEST_PATTERN` and
`TEST_WORKERS`; source capture and test lifetime use the shared owner.

Host operation records, output suggestions and cleanup use the verified archive
selected by [hub/release.json](hub/release.json). The existing
daily cleanup timer invokes that archived owner; runtime SDK locks are separate.

The released SDK reads interpreter definitions in filename order: one to four
TOML files, including hidden files, with at most 32 directory entries and a
64 KiB limit per definition. Key and CA references name sibling files; key names
need no `.key` suffix. The SDK captures their bytes once at startup and owns
credential admission and TLS trust. SECS retains its conversation policy.

The provider has no IP network. API, same-origin Upload and interpreter HTTPS use the shared `/run/nmr-api-proxy/proxy.sock` socket; the shared service admits the selected destination authorities. Native workers and scientific input grants are unchanged.

The shared service must admit `api.openai.com:443` before activating this source. ProArt activation with this topology remains unqualified; this change does not synchronize or restart that deployment.
