override PYTHON_BASE = $(PROVIDER_PYTHON_BASE)
unexport VARIANT
override UV_IMAGE := ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0
PACKAGES_LOCK_IMAGE_TAG := secs-repro/packages-lock
packages_image_tag = secs-repro/packages-$(1):local

.PHONY: packages/base-images/pull packages/lock-image packages/locks/write
.PHONY: packages/cpu/wheelhouse packages/gpu/wheelhouse packages/wheelhouse
.PHONY: packages/cpu/image packages/gpu/image packages/image packages/images packages/images/retire
DOCKER_MAKE_TARGETS += packages/images/retire

packages/images/retire:
	@cd "$(REPOSITORY_ROOT)"
	python3 -B -m tools.retire_images
DOCKER_MAKE_TARGETS += packages/base-images/pull packages/lock-image packages/locks/write \
	packages/cpu/wheelhouse packages/gpu/wheelhouse packages/wheelhouse \
	packages/cpu/image packages/gpu/image packages/image packages/images

packages/base-images/pull:
	$(DOCKER) pull "$(PYTHON_BASE)"
	$(DOCKER) pull "$(UV_IMAGE)"

packages/lock-image:
	@$(DOCKER) build --quiet --network none --pull=false \
		--build-arg PYTHON_BASE="$(PYTHON_BASE)" \
		--build-arg UV_IMAGE="$(UV_IMAGE)" \
		--file containers/packages/Dockerfile.lock \
		--tag "$(PACKAGES_LOCK_IMAGE_TAG)" .

packages/locks/write:
	@$(DOCKER_MAKE) --no-print-directory wheelhouse/lock PROFILE=packages-cpu
	$(DOCKER_MAKE) --no-print-directory wheelhouse/lock PROFILE=packages-gpu

packages/cpu/wheelhouse:
	@$(DOCKER_MAKE) --no-print-directory packages/wheelhouse VARIANT=cpu

packages/gpu/wheelhouse:
	@$(DOCKER_MAKE) --no-print-directory packages/wheelhouse VARIANT=gpu

packages/wheelhouse: private export SECS_PACKAGES_VARIANT := $(value VARIANT)
packages/wheelhouse:
	@case "$$SECS_PACKAGES_VARIANT" in cpu|gpu) ;; *) printf '%s\n' 'VARIANT must be cpu or gpu.' >&2; exit 2 ;; esac
	$(DOCKER_MAKE) --no-print-directory wheelhouse/acquire PROFILE="packages-$$SECS_PACKAGES_VARIANT"
	$(DOCKER_MAKE) --no-print-directory wheelhouse/acquire PROFILE=native

packages/cpu/image:
	@$(DOCKER_MAKE) --no-print-directory packages/image VARIANT=cpu

packages/gpu/image:
	@$(DOCKER_MAKE) --no-print-directory packages/image VARIANT=gpu

packages/image: private export SECS_BUILD_VARIANT := $(value VARIANT)
packages/image:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	case "$$SECS_BUILD_VARIANT" in
		cpu) package_tag='$(call packages_image_tag,cpu)' ;;
		gpu) package_tag='$(call packages_image_tag,gpu)' ;;
		*) printf '%s\n' 'VARIANT must be cpu or gpu.' >&2; exit 2 ;;
	esac
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	revision=$$(git -C "$(REPOSITORY_ROOT)" rev-parse --verify HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation build --profile "packages-$$SECS_BUILD_VARIANT" --engine "$$SECS_DOCKER_ENDPOINT" --wheelhouse "$$wheelhouse_directory" --output images.json --revision "$$revision")
	stage="$$run/inputs/build"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	mkdir -m 700 "$$stage"
	open_artifact_log "$$run"
	$(call build_installer,packages,$${SECS_BUILD_VARIANT})
	$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool WHEELHOUSE="$$wheelhouse_directory"
	source tools/wheelhouse.sh
	select_wheels "packages-$$SECS_BUILD_VARIANT" packages "$(PYTHON_BASE)"
	select_wheels native native "$(PYTHON_BASE)"
	source_id=$$(python3 tools/packages_stream_inputs.py "$$stage" "$(REPOSITORY_ROOT)" "$$SECS_BUILD_VARIANT")
	wheel_id=$$(python3 -B tools/wheelhouse_inputs.py context "$$stage" --pool "$$wheelhouse_directory")
	id=$$(printf '%s\n' "$(PYTHON_BASE)" "$$SECS_BUILD_VARIANT" "$(WHEELHOUSE_TOOL_SHA256)" "$$source_id" "$$wheel_id" | sha256sum | cut -d' ' -f1)
	secs_engine_active=1
	if python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/context.py --manifest "$$stage/context.json" | \
	$(DOCKER) build --quiet --network none --pull=false \
		--build-arg PYTHON_BASE="$(PYTHON_BASE)" \
		--build-arg PACKAGES_INPUT_ID="$$id" \
		--build-arg PACKAGES_VARIANT="$$SECS_BUILD_VARIANT" \
		--iidfile "$$stage/image-id" --file containers/packages/Dockerfile - > /dev/null; then
		:
	else
		printf '%s\n' 'Package stream or image build failed; no image tag was published.' >&2
		exit 1
	fi
	secs_engine_active=0
	image=$$(cat "$$stage/image-id")
	[[ $$image =~ ^sha256:[0-9a-f]{64}$$ ]] || { printf '%s\n' 'Docker returned an invalid package image ID.' >&2; exit 1; }
	$(DOCKER) tag "$$image" "secs-repro/packages-$$SECS_BUILD_VARIANT:inputs-$$id"
	$(DOCKER) tag "$$image" "$$package_tag"
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" publish "$$run" --image-id-file "$$stage/image-id" \
		--tag "secs-repro/packages-$$SECS_BUILD_VARIANT:inputs-$$id" --tag "$$package_tag"
	printf '%s\n' "$$image"
	retire_images_after_operation "$(REPOSITORY_ROOT)"

packages/images: packages/cpu/image packages/gpu/image
