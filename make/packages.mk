override PACKAGES_PYTHON_VERSION := 3.12.16
override PYTHON_BASE = $(PROVIDER_PYTHON_BASE)
override UV_IMAGE := ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b
PACKAGES_LOCK_IMAGE_TAG := secs-repro/packages-lock
packages_image_tag = secs-repro/packages-$(1):local

.PHONY: packages/base-images/pull packages/lock-image packages/locks/write
.PHONY: packages/cpu/wheelhouse packages/gpu/wheelhouse packages/wheelhouse
.PHONY: packages/cpu/image packages/gpu/image packages/image packages/images packages/images/retire
DOCKER_MAKE_TARGETS += packages/images/retire

packages/images/retire:
	@cd "$(REPOSITORY_ROOT)"
	python3 -m tools.retire_images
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

packages/image:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	case "$(VARIANT)" in
		cpu|gpu) ;;
		*) printf '%s\n' 'VARIANT must be cpu or gpu.' >&2; exit 2 ;;
	esac
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	stage=$$(mktemp -d /tmp/secs-package-inputs.XXXXXXXX)
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_uncertain_stage "$$stage"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	$(call build_installer,packages,$(VARIANT))
	$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool WHEELHOUSE="$$wheelhouse_directory"
	source tools/wheelhouse.sh
	select_wheels "packages-$(VARIANT)" packages "$(PYTHON_BASE)"
	select_wheels native native "$(PYTHON_BASE)"
	source_id=$$(python3 tools/packages_stream_inputs.py "$$stage" "$(REPOSITORY_ROOT)" "$(VARIANT)")
	wheel_id=$$(python3 -B tools/wheelhouse_inputs.py context "$$stage" --pool "$$wheelhouse_directory")
	id=$$(printf '%s\n' "$(PYTHON_BASE)" "$(VARIANT)" "$(WHEELHOUSE_TOOL_SHA256)" "$$source_id" "$$wheel_id" | sha256sum | cut -d' ' -f1)
	secs_engine_active=1
	if python3 -I -S -B tools/bootstrap/acquisition/acquisition_tool/context.py --manifest "$$stage/context.json" | \
	$(DOCKER) build --quiet --network none --pull=false \
		--build-arg PYTHON_BASE="$(PYTHON_BASE)" \
		--build-arg PACKAGES_INPUT_ID="$$id" \
		--build-arg PACKAGES_VARIANT="$(VARIANT)" \
		--iidfile "$$stage/image-id" --file containers/packages/Dockerfile - > /dev/null; then
		:
	else
		retain_build_receipt "$$stage"
		printf '%s\n' 'Package stream or image build failed; no image tag was published.' >&2
		exit 1
	fi
	secs_engine_active=0
	image=$$(cat "$$stage/image-id")
	[[ $$image =~ ^sha256:[0-9a-f]{64}$$ ]] || { printf '%s\n' 'Docker returned an invalid package image ID.' >&2; exit 1; }
	$(DOCKER) tag "$$image" "secs-repro/packages-$(VARIANT):inputs-$$id"
	$(DOCKER) tag "$$image" "$(call packages_image_tag,$(VARIANT))"
	printf '%s\n' "$$image"
	retire_images_after_operation "$(REPOSITORY_ROOT)"

packages/images: packages/cpu/image packages/gpu/image
