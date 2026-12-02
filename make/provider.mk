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

.PHONY: test/deployment test/deployment/wheelhouse test/deployment/release-asset test/deployment/acquisition-network test/deployment/e2e
DOCKER_MAKE_TARGETS += test/deployment/e2e test/deployment/acquisition-network
test/deployment:
	@cd "$(REPOSITORY_ROOT)"
	PYTHONPATH="$(REPOSITORY_ROOT)" python3 -B -m unittest discover -v -s tests/deployment -p 'test_*.py'

test/deployment/wheelhouse:
	@cd "$(REPOSITORY_ROOT)"
	python3 -B -m unittest discover -v -s tests/deployment -p 'test_shared_wheelhouse.py'

test/deployment/release-asset:
	@cd "$(REPOSITORY_ROOT)"
	python3 -B -m unittest discover -v -s tests/deployment -p 'test_release_asset.py'

.PHONY: test/deployment/e2e
test/deployment/acquisition-network:
	@cd "$(REPOSITORY_ROOT)"
	DEPLOYMENT_TEST_IMAGE="$(PYTHON_BASE)" python3 -B -m unittest discover -v -s tests/deployment_acquisition -p 'test_acquisition_*.py'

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
	secs_acquire online "$(PROVIDER_PYTHON_BASE)" grants application

provider/wheelhouse:
	@$(DOCKER_MAKE) --no-print-directory wheelhouse/acquire PROFILE=provider

provider/native-wheelhouse:
	@$(DOCKER_MAKE) --no-print-directory wheelhouse/acquire PROFILE=native

provider/image:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	revision=$$(git -C "$(REPOSITORY_ROOT)" rev-parse --verify HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation build --profile provider --engine "$$SECS_DOCKER_ENDPOINT" --wheelhouse "$$wheelhouse_directory" --output images.json --revision "$$revision")
	stage="$$run/inputs/build"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	mkdir -m 700 "$$stage"
	open_artifact_log "$$run"
	$(call build_installer,provider)
	$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool WHEELHOUSE="$$wheelhouse_directory"
	source tools/wheelhouse.sh
	select_wheels provider provider "$(PROVIDER_PYTHON_BASE)"
	cp "$$stage/provider.json" "$$stage/manifest.json"
	source_id=$$(python3 tools/provider_stream_inputs.py "$$stage" "$(REPOSITORY_ROOT)")
	wheel_id=$$(python3 -B tools/wheelhouse_inputs.py context "$$stage" --pool "$$wheelhouse_directory")
	id=$$(printf '%s\n' "$(PROVIDER_PYTHON_BASE)" "$(WHEELHOUSE_TOOL_SHA256)" "$$source_id" "$$wheel_id" | sha256sum | cut -d' ' -f1)
	secs_engine_active=1
	if python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/context.py --manifest "$$stage/context.json" | \
	$(DOCKER) build --quiet --network none --pull=false \
		--build-arg PYTHON_BASE="$(PROVIDER_PYTHON_BASE)" \
		--build-arg PROVIDER_INPUT_ID="$$id" \
		--iidfile "$$stage/image-id" --file containers/provider/Dockerfile - > /dev/null; then
		:
	else
		printf '%s\n' 'Provider stream or image build failed; no image tag was published.' >&2
		exit 1
	fi
	secs_engine_active=0
	image=$$(cat "$$stage/image-id")
	[[ $$image =~ ^sha256:[0-9a-f]{64}$$ ]] || { printf '%s\n' 'Docker returned an invalid provider image ID.' >&2; exit 1; }
	$(DOCKER) tag "$$image" "secs-repro/provider:inputs-$$id"
	$(DOCKER) tag "$$image" "$(PROVIDER_IMAGE_TAG)"
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" publish "$$run" --image-id-file "$$stage/image-id" \
		--tag "secs-repro/provider:inputs-$$id" --tag "$(PROVIDER_IMAGE_TAG)"
	printf '%s\n' "$$image"
	retire_images_after_operation "$(REPOSITORY_ROOT)"

# Source maintenance uses the trusted checked-in updater, without Docker or a wheelhouse.
.PHONY: provider-tools/verify-checked-in-source-hashes provider-tools/update-checked-in-source-from-pinned-release provider-tools/import-checked-in-source
provider-tools/verify-checked-in-source-hashes:
	@bash make/bootstrap/acquisition/acquisition_tool/maintain_source.sh verify --source-dir make/bootstrap/acquisition

provider-tools/update-checked-in-source-from-pinned-release:
	@bash make/bootstrap/acquisition/acquisition_tool/maintain_source.sh update --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json

provider-tools/import-checked-in-source: private export SOURCE_ARCHIVE_INPUT := $(if $(filter command line,$(origin INPUT_RELEASE_ARCHIVE)),$(value INPUT_RELEASE_ARCHIVE))
provider-tools/import-checked-in-source:
	@test -n "$${SOURCE_ARCHIVE_INPUT}" || { printf '%s\n' 'Set INPUT_RELEASE_ARCHIVE=<archive path> on the Make command line.' >&2; exit 2; }
	@bash make/bootstrap/acquisition/acquisition_tool/maintain_source.sh import --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json --archive "$${SOURCE_ARCHIVE_INPUT}"
