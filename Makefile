SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.ONESHELL:
.DEFAULT_GOAL := help

override REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
include make/bootstrap/acquisition/tools/provider.mk

override HOST_PYTHON := python3 -B
override HOST_UID := $(shell id -u)
override HOST_GID := $(shell id -g)
override export SECS_ASSET_ROOT := $(REPOSITORY_ROOT)
override export CANDIDATE_GPU := $(value CANDIDATE_GPU)
override CHECKPOINT_SPECS := $(wildcard checkpoints/*/checkpoint.toml)
CHECKPOINT_SPEC ?= $(CHECKPOINT_SPECS)
override CHECKPOINT_DIRECTORY = $(patsubst %/,%,$(dir $(CHECKPOINT_SPEC)))
override CHECKPOINT_WEIGHTS := $(CHECKPOINT_DIRECTORY)/secs-v3.safetensors
override CHECKPOINT_MANIFEST := $(CHECKPOINT_DIRECTORY)/manifest.json
CHECKPOINT_IMAGE_TAG := secs-repro/checkpoint-extractor:local
packages_image_tag = secs-repro/packages-$(1):local

# Domain operations use the same explicit route and engine selection as build.
# They never choose a second engine or maintain a package/image profile roster.
.PHONY: help checkpoint checkpoint/manifest provider/support/check provider/support/write
help:
	@printf '%s\n' \
	'Shared infrastructure: packages/tool packages/prepare packages/lock packages/stage packages/apply packages/acquire packages/check build test images/retire up down config status logs.' \
	'Use PROFILE from compose/images.yaml, TEST_SUITE from compose/test.yml, WHEELHOUSE, DOCKER_CONTEXT and NETWORK_INTERFACE explicitly.' \
	'SECS science: checkpoint, checkpoint/manifest, molformer/cache, candidates, candidates/qualification, fixtures/frontend-reference/write, fixtures/input/write.' \
	'Build their declared environments first; CPU and GPU environments each resolve one complete lock.' \
	'Candidate/index and mock modes remain checked-in deployment choices.'

checkpoint checkpoint/manifest: private export ARCHIVE_INPUT := $(if $(filter command line,$(origin ARCHIVE)),$(value ARCHIVE),)
checkpoint checkpoint/manifest: private export ARCHIVE_URL_INPUT := $(if $(filter command line,$(origin ARCHIVE_URL)),$(value ARCHIVE_URL),)
checkpoint checkpoint/manifest: private export CHECKPOINT_PRECISION_INPUT := $(if $(filter command line,$(origin CHECKPOINT_PRECISION)),$(value CHECKPOINT_PRECISION),)
checkpoint checkpoint/manifest:
	@$(provider_inputs); route=none; \
	if [[ '$@' == checkpoint && -z $$ARCHIVE_INPUT ]]; then route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); fi; \
	exec bash make/checkpoint.sh '$@' "$$NMR_SELECTED_DOCKER_ENDPOINT" "$(CHECKPOINT_SPEC)" "$$route"

provider/support/check:
	@python3 -B tools/project_support_catalog.py check docs/index.html
	python3 -B tools/check_support_catalog_boundary.py src/secs_inference
	python3 -B tools/check_secs_source_lock.py
provider/support/write:
	@python3 -B tools/project_support_catalog.py write docs/index.html

include make/molformer.mk
include make/candidates.mk
include make/candidate-qualification.mk
include make/fixtures.mk

.PHONY: test/provider/e2e interpreter/model-behavior
test/provider/e2e:
	@$(provider_inputs); exec bash make/provider-e2e.sh "$$NMR_SELECTED_DOCKER_ENDPOINT" "$(CHECKPOINT_DIRECTORY)"

interpreter/model-behavior: private export LIVE_CONFIG_DIR_INPUT := $(value CONFIG_DIR)
interpreter/model-behavior: private export LIVE_KEY_DIRECTORY_INPUT := $(value KEY_DIR)
interpreter/model-behavior:
	@$(provider_inputs)
	route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN")
	config=$$(realpath -e -- "$$LIVE_CONFIG_DIR_INPUT")
	keys=$$(realpath -e -- "$$LIVE_KEY_DIRECTORY_INPUT")
	source "$(provider_tools)/container_operation.sh"
	operation_begin "$(REPOSITORY_ROOT)" test interpreter-model-behavior tests.json
	run=$$operation_record_run
	operation_metadata "$$run/inputs/image.id" image inspect --format '{{.Id}}' secs-repro/provider:local
	image=$$(< "$$run/inputs/image.id")
	operation_call --controller --acquisition-receipt "$$run/logs/acquisition.retired" 'live interpreter model behavior' untimed stdio \
		bash "$(provider_tools)/acquire.sh" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$image" "$$route" \
		--retired-receipt "$$run/logs/acquisition.retired" --init --read-only --cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 256m --memory-swap 256m --tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m \
		--mount "type=bind,src=$$config,dst=/run/config/provider,readonly" \
		--mount "type=bind,src=$$keys,dst=/run/config/provider/interpreter.d,readonly" \
		--mount "type=bind,src=$(REPOSITORY_ROOT)/tests/model_behavior,dst=/tests,readonly" \
		--entrypoint python -- -P /tests/test_interpreter_live.py --failfast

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
