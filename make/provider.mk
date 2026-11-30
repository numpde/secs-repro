override PROVIDER_IMAGE_TAG := secs-repro/provider:local
override PROVIDER_PYTHON_BASE := docker.io/library/python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d
override WHEELHOUSE_TOOL_NAME := $(shell python3 -c 'import json; print(json.load(open("builds/wheelhouse-release.json"))["name"])')
override WHEELHOUSE_TOOL_SHA256 := $(shell python3 -c 'import json; print(json.load(open("builds/wheelhouse-release.json"))["sha256"])')
override WHEELHOUSE_TOOL_URL := $(shell python3 -c 'import json; print(json.load(open("builds/wheelhouse-release.json"))["url"])')
export REPOSITORY_ROOT

# The source capture and immutable image remain owned by the caller's stage and lock.
define build_installer
	python3 tools/$(1)_stream_inputs.py "$$stage" "$(REPOSITORY_ROOT)" $(2) --installer > /dev/null
	secs_engine_active=1
	if tar -C "$$stage/installer-inputs" -cf - . | \
	$(DOCKER) build --quiet --network none --pull=false --target installer \
		--build-arg PYTHON_BASE="$(PROVIDER_PYTHON_BASE)" \
		--iidfile "$$stage/installer-image-id" --file containers/$(1)/Dockerfile - > /dev/null; then
		secs_engine_active=0
	else
		printf '%s\n' 'Installer build failed; preserve its captured inputs until daemon completion is established.' >&2
		exit 1
	fi
	installer_id=$$(cat "$$stage/installer-image-id")
	[[ $$installer_id =~ ^sha256:[0-9a-f]{64}$$ ]] || { printf '%s\n' 'Docker returned an invalid installer image ID.' >&2; exit 1; }
endef

# Initialization is a host filesystem operation, not a build or API operation.
# Pass the literal name through the environment to keep shell syntax out of it.
.PHONY: provider/deployment/init provider/deployment/config provider/deployment/grant provider/deployment/up
.PHONY: provider/deployment/status provider/deployment/down provider/deployment/update provider/deployment/retire-api provider/logs test/deployment
.PHONY: test/deployment/e2e test/deployment/acquisition-network test/deployment/wheelhouse test/deployment/release-asset
DOCKER_MAKE_TARGETS += provider/deployment/config provider/deployment/grant provider/deployment/up provider/deployment/status \
	provider/deployment/down provider/deployment/retire-api provider/logs test/deployment/e2e
DOCKER_MAKE_TARGETS += provider/deployment/update test/deployment/acquisition-network
DOCKER_MAKE_TARGETS += provider/credential/install provider/interpreter-key/install
provider/deployment/init provider/deployment/config provider/deployment/grant provider/deployment/up provider/deployment/update provider/deployment/status provider/deployment/down provider/deployment/retire-api provider/logs: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/init: private export SECS_WORKER_TARGET := $(if $(filter command line,$(origin TARGET)),$(value TARGET),)
provider/deployment/init: private export SECS_USE_MOCK_INDEX := $(if $(filter command line,$(origin USE_MOCK_INDEX)),$(value USE_MOCK_INDEX),0)
provider/deployment/init: private export SECS_USE_MOCK_RUNNER := $(if $(filter command line,$(origin USE_MOCK_RUNNER)),$(value USE_MOCK_RUNNER),0)
provider/deployment/config provider/deployment/grant provider/deployment/up provider/deployment/update: private export SECS_USE_MOCK_INDEX := $(if $(filter command line,$(origin USE_MOCK_INDEX)),$(value USE_MOCK_INDEX),)
provider/deployment/config provider/deployment/grant provider/deployment/up provider/deployment/update: private export SECS_MOCK_FLAG_SUPPLIED := $(if $(filter command line,$(origin USE_MOCK_RUNNER)),1,0)
provider/deployment/status provider/deployment/down provider/deployment/retire-api provider/logs: private export SECS_MOCK_FLAG_SUPPLIED := $(if $(filter command line,$(origin USE_MOCK_INDEX) $(origin USE_MOCK_RUNNER)),1,0)
provider/deployment/init provider/deployment/config provider/deployment/grant provider/deployment/up provider/deployment/status provider/deployment/down provider/deployment/retire-api provider/logs:
	@cd "$(REPOSITORY_ROOT)"
	if [[ "$${SECS_MOCK_FLAG_SUPPLIED:-0}" == 1 ]]; then printf '%s\n' 'USE_MOCK_RUNNER is selected during init; USE_MOCK_INDEX is accepted during init, config, grant or up.' >&2; exit 2; fi
	python3 -m deployment.provider_deployment "$(@F)" "$${DEPLOYMENT_INPUT}"
	if [[ "$(@F)" == up ]]; then
		$(DOCKER_MAKE) --no-print-directory packages/images/retire || printf '%s\n' 'Deployment started; image retirement was incomplete. Retry make packages/images/retire.' >&2
	fi

.PHONY: provider/credential/install provider/interpreter-key/install
provider/credential/install provider/interpreter-key/install: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/credential/install provider/interpreter-key/install: private export SECRET_SOURCE_INPUT := $(value SOURCE)
provider/credential/install provider/interpreter-key/install: private export INTERPRETER_KEY_NAME_INPUT := $(value KEY_NAME)
provider/credential/install provider/interpreter-key/install:
	@cd "$(REPOSITORY_ROOT)"
	key_name=()
	if [[ "$(@F)" == install && "$@" == provider/interpreter-key/install ]]; then key_name=(--key-name "$${INTERPRETER_KEY_NAME_INPUT}"); fi
	python3 -m deployment.provider_deployment "$(word 2,$(subst /, ,$@))-install" "$${DEPLOYMENT_INPUT}" --source "$${SECRET_SOURCE_INPUT}" "$${key_name[@]}"

.PHONY: provider/deployment/update
provider/deployment/update: private export SECS_UPDATE_WORKER := $(value UPDATE_WORKER)
provider/deployment/update:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	test "$(origin DEPLOYMENT)" = command\ line || { printf '%s\n' 'DEPLOYMENT must be set on the command line.' >&2; exit 2; }
	@if [[ "$${SECS_MOCK_FLAG_SUPPLIED:-0}" == 1 ]]; then printf '%s\n' 'USE_MOCK_RUNNER is selected during init; USE_MOCK_INDEX is accepted during init, config, grant, up or update.' >&2; exit 2; fi
	@cd "$(REPOSITORY_ROOT)"
	case "$$SECS_UPDATE_WORKER" in ''|cpu|gpu) ;; *) printf '%s\n' 'UPDATE_WORKER must be cpu, gpu, or omitted.' >&2; exit 2 ;; esac
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	image_id=$$($(DOCKER_MAKE) --no-print-directory provider/image WHEELHOUSE="$$wheelhouse_directory")
	worker_args=()
	if [[ -n $$SECS_UPDATE_WORKER ]]; then
		worker_id=$$($(DOCKER_MAKE) --no-print-directory "packages/$$SECS_UPDATE_WORKER/image" WHEELHOUSE="$$wheelhouse_directory")
		worker_args=(--worker-image-id "$$worker_id")
	fi
	python3 -m deployment.provider_deployment update "$${DEPLOYMENT_INPUT}" --provider-image-id "$$image_id" "$${worker_args[@]}"
	exec {secs_image_lock_fd}<&-
	$(DOCKER_MAKE) --no-print-directory packages/images/retire || printf '%s\n' 'Deployment updated; image retirement was incomplete. Retry make packages/images/retire.' >&2

test/deployment:
	@cd "$(REPOSITORY_ROOT)"
	python3 -B -m unittest discover -v -s tests/deployment -p 'test_*.py'

test/deployment/wheelhouse:
	@cd "$(REPOSITORY_ROOT)"
	python3 -B -m unittest discover -v -s tests/deployment -p 'test_shared_wheelhouse.py'

test/deployment/release-asset:
	@cd "$(REPOSITORY_ROOT)"
	python3 -B -m unittest discover -v -s tests/deployment -p 'test_release_asset.py'

.PHONY: test/deployment/e2e
test/deployment/acquisition-network:
	@cd "$(REPOSITORY_ROOT)"
	DEPLOYMENT_TEST_IMAGE="$(PYTHON_BASE)" python3 -B -m unittest discover -v -s tests/deployment_acquisition -p test_acquisition_network.py

test/deployment/e2e:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@cd "$(REPOSITORY_ROOT)"
	image=$$($(DOCKER_MAKE) --no-print-directory provider/image)
	native_image=$$($(DOCKER_MAKE) --no-print-directory packages/cpu/image)
	DEPLOYMENT_TEST_IMAGE="$$image" DEPLOYMENT_NATIVE_TEST_IMAGE="$$native_image" python3 -m unittest discover -v -s tests/deployment_e2e -p 'test_*.py'
	retire_images_after_operation "$(REPOSITORY_ROOT)"

.PHONY: provider/wheelhouse provider/native-wheelhouse provider/wheelhouse/tool provider/image
.PHONY: provider/support/check provider/support/write
DOCKER_MAKE_TARGETS += provider/wheelhouse provider/native-wheelhouse provider/wheelhouse/tool provider/image

provider/support/check:
	@python3 -B tools/project_support_catalog.py check docs/index.html
	@python3 -B tools/check_support_catalog_boundary.py src/secs_inference
	@python3 -B tools/check_secs_source_lock.py

provider/support/write:
	@python3 -B tools/project_support_catalog.py write docs/index.html

provider/wheelhouse/tool:
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot acquire the wheelhouse tool as host UID 0.' >&2
		exit 2
	fi
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	if python3 -m tools.acquire_release_asset check "$$wheelhouse_directory" "$(WHEELHOUSE_TOOL_NAME)" "$(WHEELHOUSE_TOOL_SHA256)" "$(WHEELHOUSE_TOOL_URL)"; then
		exit 0
	else
		status=$$?
	fi
	if test "$$status" -ne 10; then exit "$$status"; fi
	source tools/acquisition.sh
	grants=(--read-only --cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 128m --memory-swap 128m \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools",dst=/workspace/tools,readonly \
		--mount type=bind,src="$$wheelhouse_directory",dst=/wheelhouse \
		--workdir /workspace --entrypoint python)
	application=( \
		-I -B -c 'import sys; sys.path.insert(0, "/workspace"); from tools.acquire_release_asset import main; raise SystemExit(main())' \
		acquire /wheelhouse "$(WHEELHOUSE_TOOL_NAME)" "$(WHEELHOUSE_TOOL_SHA256)" "$(WHEELHOUSE_TOOL_URL)")
	secs_acquire "$(PROVIDER_PYTHON_BASE)" grants application

provider/wheelhouse:
	@$(DOCKER_MAKE) --no-print-directory wheelhouse/acquire PROFILE=provider

provider/native-wheelhouse:
	@$(DOCKER_MAKE) --no-print-directory wheelhouse/acquire PROFILE=native

provider/image:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	stage=$$(mktemp -d /tmp/secs-provider-inputs.XXXXXXXX)
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_uncertain_stage "$$stage"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	$(call build_installer,provider)
	$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool WHEELHOUSE="$$wheelhouse_directory"
	source tools/wheelhouse.sh
	select_wheels provider provider "$(PROVIDER_PYTHON_BASE)"
	cp "$$stage/provider.json" "$$stage/manifest.json"
	source_id=$$(python3 tools/provider_stream_inputs.py "$$stage" "$(REPOSITORY_ROOT)")
	wheel_id=$$(python3 -B tools/wheelhouse_inputs.py context "$$stage" --pool "$$wheelhouse_directory")
	id=$$(printf '%s\n' "$(PROVIDER_PYTHON_BASE)" "$(WHEELHOUSE_TOOL_SHA256)" "$$source_id" "$$wheel_id" | sha256sum | cut -d' ' -f1)
	secs_engine_active=1
	if python3 -I -S -B tools/bootstrap/acquisition/acquisition_tool/context.py --manifest "$$stage/context.json" | \
	$(DOCKER) build --quiet --network none --pull=false \
		--build-arg PYTHON_BASE="$(PROVIDER_PYTHON_BASE)" \
		--build-arg PROVIDER_INPUT_ID="$$id" \
		--iidfile "$$stage/image-id" --file containers/provider/Dockerfile - > /dev/null; then
		:
	else
		retain_build_receipt "$$stage"
		printf '%s\n' 'Provider stream or image build failed; no image tag was published.' >&2
		exit 1
	fi
	secs_engine_active=0
	image=$$(cat "$$stage/image-id")
	[[ $$image =~ ^sha256:[0-9a-f]{64}$$ ]] || { printf '%s\n' 'Docker returned an invalid provider image ID.' >&2; exit 1; }
	$(DOCKER) tag "$$image" "secs-repro/provider:inputs-$$id"
	$(DOCKER) tag "$$image" "$(PROVIDER_IMAGE_TAG)"
	printf '%s\n' "$$image"
	retire_images_after_operation "$(REPOSITORY_ROOT)"

# Source maintenance uses the trusted checked-in updater, without Docker or a wheelhouse.
.PHONY: provider-tools/verify-checked-in-source-hashes provider-tools/update-checked-in-source-from-pinned-release provider-tools/import-checked-in-source
provider-tools/verify-checked-in-source-hashes:
	@bash tools/bootstrap/acquisition/acquisition_tool/maintain_source.sh verify --source-dir tools/bootstrap/acquisition

provider-tools/update-checked-in-source-from-pinned-release:
	@bash tools/bootstrap/acquisition/acquisition_tool/maintain_source.sh update --source-dir tools/bootstrap/acquisition --pin-file requirements/provider-tools-source.json

provider-tools/import-checked-in-source: private export SOURCE_ARCHIVE_INPUT := $(if $(filter command line,$(origin INPUT_RELEASE_ARCHIVE)),$(value INPUT_RELEASE_ARCHIVE))
provider-tools/import-checked-in-source:
	@test -n "$${SOURCE_ARCHIVE_INPUT}" || { printf '%s\n' 'Set INPUT_RELEASE_ARCHIVE=<archive path> on the Make command line.' >&2; exit 2; }
	@bash tools/bootstrap/acquisition/acquisition_tool/maintain_source.sh import --source-dir tools/bootstrap/acquisition --pin-file requirements/provider-tools-source.json --archive "$${SOURCE_ARCHIVE_INPUT}"
