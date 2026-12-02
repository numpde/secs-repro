.PHONY: test/input/image
DOCKER_MAKE_TARGETS += test/input/image

test/input/image:
	@source tools/image_operation_lock.sh
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	cpu_packages_image=$$($(DOCKER_MAKE) --no-print-directory packages/cpu/image)
	cpu_packages_tag=$$($(DOCKER) image inspect --format 'secs-repro/packages-cpu:inputs-{{index .Config.Labels "io.secs-repro.packages.input-id"}}' "$$cpu_packages_image")
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	revision=$$(git -C "$(REPOSITORY_ROOT)" rev-parse --verify HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation build --profile test-input --engine "$$SECS_DOCKER_ENDPOINT" --wheelhouse "$$wheelhouse_directory" --output images.json --revision "$$revision")
	stage="$$run/inputs/build"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	mkdir -m 700 "$$stage"
	open_artifact_log "$$run"
	source tools/wheelhouse.sh
	select_wheels provider provider "$(PYTHON_BASE)"
	python3 -B tools/wheelhouse_inputs.py test-inputs "$$stage" --repository "$(REPOSITORY_ROOT)"
	python3 -B tools/wheelhouse_inputs.py context "$$stage" --pool "$$wheelhouse_directory" > /dev/null
	secs_engine_active=1
	if python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/context.py --manifest "$$stage/context.json" | \
	$(DOCKER) build --quiet --network none --pull=false --build-arg PACKAGES_IMAGE="$$cpu_packages_tag" \
		--iidfile "$$stage/image-id" --file tests/input/Dockerfile - > /dev/null; then
		secs_engine_active=0
	else
		printf '%s\n' 'Input test image failed; no tests were started.' >&2
		exit 1
	fi
	image=$$(cat "$$stage/image-id")
	[[ $$image =~ ^sha256:[0-9a-f]{64}$$ ]] || { printf '%s\n' 'Docker returned an invalid test image ID.' >&2; exit 1; }
	# The outer test owner prunes images after borrowing this untagged output.
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" publish "$$run" --image-id-file "$$stage/image-id" --untagged
	printf '%s\n' "$$image"

.PHONY: test/integration test/integration/challenges test/support
.PHONY: test/integration/challenges/bruker
.PHONY: test/integration/bruker-reference test/provider test/provider/configuration
.PHONY: test/integration/jcamp-reference test/qualification-tools
.PHONY: test/input test/input/normative test/input/adversarial test/input/scenarios
.PHONY: test/reference-decoder-spike
DOCKER_MAKE_TARGETS += test/input test/input/normative test/input/adversarial test/input/scenarios \
	test/integration test/integration/challenges test/integration/challenges/bruker \
	test/integration/bruker-reference test/integration/jcamp-reference \
	test/qualification-tools test/support test/reference-decoder-spike test/provider test/provider/configuration \
	test/provider/e2e test/provider/mock-runner/e2e

test/input: private INPUT_TEST_START := /tests/input
test/input/normative: private INPUT_TEST_START := /tests/input/normative
test/input/adversarial: private INPUT_TEST_START := /tests/input/adversarial
test/input/scenarios: private INPUT_TEST_START := /tests/input/scenarios
test/input test/input/normative test/input/adversarial test/input/scenarios:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	input_test_image=$$($(DOCKER_MAKE) --no-print-directory test/input/image)
	cache_dir=$$(realpath -e "$(MOLFORMER_CACHE)")
	input_reference_build_id=$$(python3 tools/frontend_reference_lock.py producer-id input "$(REPOSITORY_ROOT)")
	$(DOCKER) run --rm --init --pull never --network none --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 2 --memory 2g --memory-swap 2g \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777 \
		--tmpfs /modules:rw,nosuid,nodev,noexec,size=16m,mode=1777 \
		--env PYTHONDONTWRITEBYTECODE=1 \
		--env PYTHONPATH=/tools \
		--env INPUT_REFERENCE_BUILD_ID="$$input_reference_build_id" \
		--env HF_HUB_CACHE=/cache/hub --env HF_HUB_OFFLINE=1 \
		--env TRANSFORMERS_OFFLINE=1 --env HF_MODULES_CACHE=/modules \
		--mount type=bind,src="$$cache_dir",dst=/cache,readonly \
		--mount type=bind,src="$(MOLFORMER_LOCK)",dst=/input/molformer.lock.toml,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools/materialize_molformer_cache.py",dst=/opt/materialize.py,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/input",dst=/tests/input,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/fixtures",dst=/fixtures,readonly \
		--mount type=bind,src="$(FRONTEND_REFERENCE_LOCK)",dst=/contracts/upstream/frontend_reference.json,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools/generate_secs_input_references.mjs",dst=/tools/generate_secs_input_references.mjs,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools/support_evidence.py",dst=/tools/support_evidence.py,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools/support_coverage.py",dst=/tools/support_coverage.py,readonly \
		--entrypoint /bin/sh "$$input_test_image" \
		-c 'python -P /opt/materialize.py --verify-only --lock /input/molformer.lock.toml --output /cache && $(if $(filter test/input,$@),python -P /tools/support_coverage.py --tests /tests --start /tests/input,python -m unittest discover -v -t /tests -s "$(INPUT_TEST_START)" -p "test_*.py")'
	retire_images_after_operation "$(REPOSITORY_ROOT)"

test/reference-decoder-spike:
	image=$$($(DOCKER_MAKE) --no-print-directory fixtures/frontend-reference/image)
	reference_lock_id=$$(python3 tools/frontend_reference_lock.py id "$(FRONTEND_REFERENCE_LOCK)")
	input_reference_build_id=$$(python3 tools/frontend_reference_lock.py producer-id input "$(REPOSITORY_ROOT)")
	timeout --signal=TERM --kill-after=5s 30s $(DOCKER) run --rm --init --pull never --network none --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 512m --memory-swap 512m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m \
		--env FRONTEND_REFERENCE_LOCK_ID="$$reference_lock_id" \
		--env INPUT_REFERENCE_BUILD_ID="$$input_reference_build_id" \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/reference_decoder",dst=/tests,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/fixtures/input",dst=/fixtures,readonly \
		--entrypoint node "$$image" --test /tests/test_reference_probe.mjs

test/integration:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot run integration tests as host UID 0.' >&2
		exit 2
	fi
	cache_dir=$$(realpath -e "$(MOLFORMER_CACHE)")
	checkpoint_dir=$$(realpath -e "$(CHECKPOINT_DIRECTORY)")
	tests_dir=$$(realpath -e tests/integration)
	fixtures_dir=$$(realpath -e tests/fixtures)
	reference_lock=$$(realpath -e "$(FRONTEND_REFERENCE_LOCK)")
	reference_build_id=$$(python3 tools/frontend_reference_lock.py producer-id frontend "$(REPOSITORY_ROOT)")
	cpu_packages_image=$$($(DOCKER_MAKE) --no-print-directory packages/cpu/image)
	# Hash verification gates cached Python imports.
	# Docker owns network denial; Transformers offline mode only makes cache misses fail promptly.
	$(DOCKER) run --rm --init --pull never --network none --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 2 --memory 3g --memory-swap 3g \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
		--tmpfs /modules:rw,nosuid,nodev,noexec,size=16m,mode=1777 \
		--env HF_HUB_CACHE=/cache/hub \
		--env TRANSFORMERS_OFFLINE=1 \
		--env HF_MODULES_CACHE=/modules \
		--env PYTHONDONTWRITEBYTECODE=1 \
		--env FRONTEND_REFERENCE_BUILD_ID="$$reference_build_id" \
		--mount type=bind,src="$(MOLFORMER_LOCK)",dst=/input/molformer.lock.toml,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools/materialize_molformer_cache.py",dst=/opt/materialize.py,readonly \
		--mount type=bind,src="$$cache_dir",dst=/cache,readonly \
		--mount type=bind,src="$$checkpoint_dir",dst=/checkpoint,readonly \
		--mount type=bind,src="$$fixtures_dir",dst=/fixtures,readonly \
		--mount type=bind,src="$$reference_lock",dst=/contracts/upstream/frontend_reference.json,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/builds/native/wheelhouse.lock",dst=/input/wheelhouse.lock,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/builds/packages-cpu/wheelhouse.lock",dst=/input/scientific-wheelhouse.lock,readonly \
		--mount type=bind,src="$$tests_dir",dst=/tests,readonly \
		--entrypoint /bin/sh "$$cpu_packages_image" \
		-c 'python -P /opt/materialize.py --verify-only --lock /input/molformer.lock.toml --output /cache && python -m unittest discover -v -s /tests -p "test_*.py"'
	retire_images_after_operation "$(REPOSITORY_ROOT)"

test/integration/bruker-reference: private REFERENCE_TEST_PATTERN := test_bruker_reference.py
test/integration/jcamp-reference: private REFERENCE_TEST_PATTERN := test_jcamp_reference.py
test/integration/bruker-reference test/integration/jcamp-reference:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot run a spectrum reference test as host UID 0.' >&2
		exit 2
	fi
	tests_dir=$$(realpath -e tests/integration)
	fixtures_dir=$$(realpath -e tests/fixtures)
	reference_lock=$$(realpath -e "$(FRONTEND_REFERENCE_LOCK)")
	reference_build_id=$$(python3 tools/frontend_reference_lock.py producer-id frontend "$(REPOSITORY_ROOT)")
	cpu_packages_image=$$($(DOCKER_MAKE) --no-print-directory packages/cpu/image)
	$(DOCKER) run --rm --init --pull never --network none --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 512m --memory-swap 512m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777 \
		--env PYTHONDONTWRITEBYTECODE=1 \
		--env FRONTEND_REFERENCE_BUILD_ID="$$reference_build_id" \
		--mount type=bind,src="$$reference_lock",dst=/contracts/upstream/frontend_reference.json,readonly \
		--mount type=bind,src="$$fixtures_dir",dst=/fixtures,readonly \
		--mount type=bind,src="$$tests_dir",dst=/tests,readonly \
		--entrypoint python "$$cpu_packages_image" \
		-m unittest discover -v -s /tests -p "$(REFERENCE_TEST_PATTERN)"
	retire_images_after_operation "$(REPOSITORY_ROOT)"

test/integration/challenges: private CHALLENGE_TEST := PublishedChallengeTest
test/integration/challenges/bruker: private CHALLENGE_TEST := PublishedChallengeTest.test_bruker_full_index_runs_one_graph_ga_generation
test/integration/challenges test/integration/challenges/bruker: private export CANDIDATE_GPU_INPUT = $(value CANDIDATE_GPU)
test/integration/challenges test/integration/challenges/bruker:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot run the published challenge tests as host UID 0.' >&2
		exit 2
	fi
	[[ "$${CANDIDATE_GPU_INPUT}" =~ ^GPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$$ ]] || {
		printf '%s\n' 'Cannot run GPU challenge tests: set CANDIDATE_GPU=GPU-<uuid> to select one NVIDIA GPU explicitly.' >&2
		exit 2
	}
	cache_dir=$$(realpath -e "$(MOLFORMER_CACHE)")
	checkpoint_dir=$$(realpath -e "$(CHECKPOINT_DIRECTORY)")
	test_file=$$(realpath -e tests/challenges/test_published_challenges.py)
	fixtures_dir=$$(realpath -e tests/fixtures/challenges)
	$(DOCKER_MAKE) --no-print-directory packages/gpu/image >/dev/null
	package_image=$$($(DOCKER) image inspect --format '{{.Id}}' "$(call packages_image_tag,gpu)")
	# The pinned full bundle peaked at 42.3 GiB; 64 GiB leaves operating headroom.
	$(DOCKER) run --rm --init --pull never --network none --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 256 --cpus 8 \
		--memory 64g --memory-swap 64g --gpus "device=$${CANDIDATE_GPU_INPUT}" \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=256m,mode=1777 \
		--tmpfs /modules:rw,nosuid,nodev,noexec,size=16m,mode=1777 \
		--env HF_HUB_CACHE=/cache/hub --env HF_HUB_OFFLINE=1 \
		--env TRANSFORMERS_OFFLINE=1 --env HF_MODULES_CACHE=/modules \
		--env PYTHONDONTWRITEBYTECODE=1 \
		--mount type=bind,src="$(MOLFORMER_LOCK)",dst=/input/molformer.lock.toml,readonly \
		--mount type=bind,src="$$cache_dir",dst=/cache,readonly \
		--mount type=bind,src="$$checkpoint_dir",dst=/checkpoint,readonly \
		--mount type=bind,src="$$fixtures_dir",dst=/fixtures/challenges,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/fixtures/bruker/F3697/1/pdata/1",dst=/fixtures/bruker/F3697/1/pdata/1,readonly \
		--mount type=bind,src="$$test_file",dst=/tests/test_published_challenges.py,readonly \
		--entrypoint python "$$package_image" \
		-P /tests/test_published_challenges.py -v "$(CHALLENGE_TEST)"
	retire_images_after_operation "$(REPOSITORY_ROOT)"

test/provider test/provider/configuration:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@tests_dir=$$(realpath -e tests/provider)
	provider_image=$$($(DOCKER_MAKE) --no-print-directory provider/image)
	$(DOCKER) run --rm --init --pull never --network none --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 512m --memory-swap 512m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777 \
		--env PYTHONPATH=/opt:/test-support \
		--tmpfs /run/config/worker:rw,nosuid,nodev,noexec,size=64k,uid=65532,gid=65532,mode=0700 \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/e2e/tls_fixture.py",dst=/test-support/tls_fixture.py,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/config/provider.toml.example",dst=/workspace/config/provider.toml.example,readonly \
		--mount type=bind,src="$$tests_dir",dst=/workspace/tests/provider,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/contracts",dst=/workspace/contracts,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/builds/provider/wheelhouse.lock",dst=/workspace/wheelhouse.lock,readonly \
		--entrypoint python "$$provider_image" \
		-m unittest discover -v -s /workspace/tests/provider -p '$(if $(filter test/provider/configuration,$@),test_worker_config_admission.py,test_*.py)'
	retire_images_after_operation "$(REPOSITORY_ROOT)"

test/qualification-tools:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot run qualification tool tests as host UID 0.' >&2
		exit 2
	fi
	tests_dir=$$(realpath -e tests/qualification)
	tools_dir=$$(realpath -e tools)
	cpu_packages_image=$$($(DOCKER_MAKE) --no-print-directory packages/cpu/image)
	$(DOCKER) run --rm --init --pull never --network none --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 2 --memory 2g --memory-swap 2g \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m \
		--env PYTHONPATH=/tools --env PYTHONDONTWRITEBYTECODE=1 \
		--mount type=bind,src="$$tools_dir",dst=/tools,readonly \
		--mount type=bind,src="$$tests_dir",dst=/tests,readonly \
		--entrypoint python "$$cpu_packages_image" \
		-P -m unittest discover -v -s /tests -p 'test_*.py'
	retire_images_after_operation "$(REPOSITORY_ROOT)"

test/support: provider/support/check test/qualification-tools test/input

.PHONY: interpreter/model-behavior
interpreter/model-behavior: private export LIVE_CONFIG_DIR_INPUT := $(value CONFIG_DIR)
interpreter/model-behavior: private export LIVE_KEY_DIRECTORY_INPUT := $(value KEY_DIR)
interpreter/model-behavior:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@test "$(HOST_UID)" -ne 0
	test -n "$${LIVE_CONFIG_DIR_INPUT}" -a -n "$${LIVE_KEY_DIRECTORY_INPUT}" || { \
		printf '%s\n' 'Set CONFIG_DIR to the provider configuration directory and KEY_DIR to its interpreter key directory. This live test makes paid model requests.' >&2; exit 2; }
	config_dir=$$(realpath -e -- "$${LIVE_CONFIG_DIR_INPUT}")
	key_dir=$$(realpath -e -- "$${LIVE_KEY_DIRECTORY_INPUT}")
	for path in "$$config_dir" "$$key_dir" "$(REPOSITORY_ROOT)"; do
		[[ "$$path" != *,* && "$$path" != *$$'\n'* ]] || { printf '%s\n' 'Live test mount paths cannot contain commas or newlines.' >&2; exit 2; }
	done
	provider_image=$$($(DOCKER_MAKE) --no-print-directory provider/image)
	source tools/acquisition.sh
	export SECS_NETWORK_INTERFACE_ORIGIN='command line' SECS_NETWORK_INTERFACE_INPUT=system
	grants=(--init --read-only --cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 256m --memory-swap 256m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777 \
		--mount "type=bind,src=$$config_dir,dst=/run/config/provider,readonly" \
		--mount "type=bind,src=$$key_dir,dst=/run/config/provider/interpreter.d,readonly" \
		--mount "type=bind,src=$(REPOSITORY_ROOT)/tests/model_behavior,dst=/tests,readonly" \
		--entrypoint python)
	application=(-P /tests/test_interpreter_live.py --failfast)
	secs_acquire online "$$provider_image" grants application
	retire_images_after_operation "$(REPOSITORY_ROOT)"

.PHONY: test/provider/e2e test/provider/mock-runner/e2e
test/provider/mock-runner/e2e:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	provider_image=$$($(DOCKER_MAKE) --no-print-directory provider/image)
	revision=$$(git -C "$(REPOSITORY_ROOT)" rev-parse --verify HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation test --profile provider-mock-runner-e2e --engine "$$SECS_DOCKER_ENDPOINT" --output test.json --revision "$$revision")
	stage="$$run/inputs/e2e"
	mkdir -m 700 "$$stage"
	umask 077
	printf 'Test run: %s\n' "$$run" >&2
	started=0
	cleanup() {
		status=$$?
		if test "$$started" -eq 1; then
			if ! test -s "$$stage/container.cid"; then
				printf '%s\n' "Test container identity is unconfirmed; retaining $$stage" >&2; exit 1
			fi
			read -r container_id < "$$stage/container.cid" || true
			[[ "$$container_id" =~ ^[a-f0-9]{64}$$ ]] || exit 1
			if ! $(DOCKER) rm --force "$$container_id" > "$$run/logs/container-removal.log" 2>&1; then
				cat "$$run/logs/container-removal.log" >&2 || true
				printf '%s\n' "Test container retirement is unconfirmed; retaining $$stage" >&2; exit 1
			fi
		fi
		if [[ $$status == 0 ]]; then
			printf '{"exit_status":0}\n' > "$$run/test.json"
			python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" complete "$$run" || status=$$?
		else
			if ! python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" fail "$$run" --exit-status "$$status"; then
				printf 'Could not publish the retired test failure; retained run: %s\n' "$$run" >&2
			fi
		fi
		record=$${run%.in-progress}
		if [[ -d $$run ]]; then record=$$run; elif [[ -d $$record.failed ]]; then record=$$record.failed; fi
		printf 'Test record: %s\n' "$$record" >&2
		if [[ $$status == 0 ]]; then retire_images_after_operation "$(REPOSITORY_ROOT)"; fi
		exit "$$status"
	}
	trap cleanup EXIT
	python3 -B -c 'import json,sys; print(json.dumps({"provider_image":sys.argv[1]}))' "$$provider_image" > "$$stage/inputs.json"
	started=1
	if timeout --signal=TERM --kill-after=5s 30s $(DOCKER) run --cidfile "$$stage/container.cid" --init --pull never --network none --read-only \
		--user "$(HOST_UID):$(HOST_GID)" --cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 1 --memory 512m --memory-swap 512m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
		--tmpfs /run/config/worker:rw,nosuid,nodev,noexec,size=64k,uid=$(HOST_UID),gid=$(HOST_GID),mode=0700 \
		--tmpfs /run/secs:rw,nosuid,nodev,noexec,size=8m,uid=$(HOST_UID),gid=$(HOST_GID),mode=700 \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/e2e",dst=/tests,readonly \
		--entrypoint /bin/sh "$$provider_image" -c '
		mkdir -m 700 /run/secs/worker /tmp/native-scratch /tmp/native-status
		printf "device = \"cpu\"\nmock_runner = true\n" > /run/config/worker/worker.toml
		chmod 600 /run/config/worker/worker.toml
		touch /run/secs/worker/.owner-session.lock; chmod 600 /run/secs/worker/.owner-session.lock
		python -I -m provider_core.runner --role secs --socket /run/secs/worker/worker.sock --scratch /tmp/native-scratch --status-directory /tmp/native-status --owner-session-lifetime --startup-seconds 2 --terminate-seconds 2 --kill-seconds 2 --cleanup-seconds 2 -- python -I -B -m provider_core.process_worker &
		runner=$$!
		trap "kill $$runner 2>/dev/null || true; wait $$runner 2>/dev/null || true" EXIT
		python -m unittest discover -v -s /tests -p test_mock_runner_e2e.py' > "$$run/logs/stdout.log" 2> "$$run/logs/stderr.log"; then test_status=0; else test_status=$$?; fi
	printf '%s\n' "$$test_status" > "$$stage/test-exit-status"
	if ! cat "$$run/logs/stdout.log"; then printf 'Could not replay test stdout; retained in %s\n' "$$run/logs/stdout.log" >&2; fi
	if ! cat "$$run/logs/stderr.log" >&2; then printf 'Could not replay test stderr; retained in %s\n' "$$run/logs/stderr.log" >&2; fi
	exit "$$test_status"
# A single retained log file has no rotated files to compress. Override the
# daemon's compression default so this bounded test logger works on either host.
test/provider/e2e:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot run the provider scenario as host UID 0.' >&2
		exit 2
	fi
	provider_image=$$($(DOCKER_MAKE) --no-print-directory provider/image)
	cpu_image=$$($(DOCKER_MAKE) --no-print-directory packages/cpu/image)
	# Translate the host owner through the selected engine namespace, as Wheelhouse does.
	controller_user=$$(python3 -B -m tools.engine_identity "$$provider_image")
	worker_user=$$(python3 -B -m tools.engine_identity "$$cpu_image")
	revision=$$(git -C "$(REPOSITORY_ROOT)" rev-parse --verify HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation test --profile provider-e2e --engine "$$SECS_DOCKER_ENDPOINT" --output test.json --revision "$$revision")
	stage="$$run/inputs/e2e"
	mkdir -m 700 "$$stage"
	umask 077
	printf 'Test run: %s\n' "$$run" >&2
	worker_started=0
	controller_started=0
	cleanup() {
		status=$$?
		for role in controller worker; do
			started_variable=$${role}_started
			if test "$${!started_variable}" -eq 0; then continue; fi
			if ! test -s "$$stage/$$role.cid"; then
				printf '%s\n' "$$role container identity is unconfirmed; retaining $$stage" >&2
				exit 1
			fi
			read -r container_id < "$$stage/$$role.cid" || true
			[[ "$$container_id" =~ ^[a-f0-9]{64}$$ ]] || exit 1
			if test "$$status" -ne 0; then
				$(DOCKER) logs --tail 80 "$$container_id" > "$$run/logs/$$role-container.log" 2>&1 || true
				cat "$$run/logs/$$role-container.log" >&2 || true
			fi
			if ! $(DOCKER) rm --force "$$container_id" > "$$run/logs/$$role-removal.log" 2>&1; then
				cat "$$run/logs/$$role-removal.log" >&2 || true
				printf '%s\n' "$$role removal is unconfirmed; retaining $$stage" >&2
				exit 1
			fi
		done
		if [[ $$status == 0 ]]; then
			printf '{"exit_status":0}\n' > "$$run/test.json"
			python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" complete "$$run" || status=$$?
		else
			if ! python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" fail "$$run" --exit-status "$$status"; then
				printf 'Could not publish the retired test failure; retained run: %s\n' "$$run" >&2
			fi
		fi
		record=$${run%.in-progress}
		if [[ -d $$run ]]; then record=$$run; elif [[ -d $$record.failed ]]; then record=$$record.failed; fi
		printf 'Test record: %s\n' "$$record" >&2
		if [[ $$status == 0 ]]; then retire_images_after_operation "$(REPOSITORY_ROOT)"; fi
		exit "$$status"
	}
	trap cleanup EXIT
	mkdir -m 700 "$$stage/socket" "$$stage/state"

	touch "$$stage/socket/.owner-session.lock"
	chmod 600 "$$stage/socket/.owner-session.lock"
	cache_dir=$$(realpath -e "$(MOLFORMER_CACHE)")
	checkpoint_dir=$$(realpath -e "$(CHECKPOINT_DIRECTORY)")
	python3 -B - "$$provider_image" "$$cpu_image" "$$checkpoint_dir/manifest.json" "$(MOLFORMER_LOCK)" "$$cache_dir" > "$$stage/inputs.json" <<'PYINPUTS'
	import json, sys
	from pathlib import Path
	from tools.wheelhouse_inputs import digest
	facts = {name: {'path': path, 'sha256': digest(Path(path))}
	         for name, path in zip(('checkpoint_manifest', 'molformer_lock'), sys.argv[3:])}
	facts.update(provider_image=sys.argv[1], worker_image=sys.argv[2], molformer_cache=sys.argv[5])
	print(json.dumps(facts))
	PYINPUTS
	worker_started=1
	$(DOCKER) run --cidfile "$$stage/worker.cid" --detach --init --pull never --network none --read-only \
		--user "$$worker_user" --cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 2 --memory 3g --memory-swap 3g \
		--log-opt max-size=1m --log-opt max-file=1 --log-opt compress=false \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
		--env SECS_WORKER_DEVICE=cpu \
		--tmpfs /run/config/worker:rw,nosuid,nodev,noexec,size=64k,uid=$${worker_user%:*},gid=$${worker_user#*:},mode=0700 \
		--tmpfs /modules:rw,nosuid,nodev,noexec,size=16m,mode=1777 \
		--env HF_HUB_CACHE=/cache/hub --env HF_HUB_OFFLINE=1 --env TRANSFORMERS_OFFLINE=1 \
		--env HF_MODULES_CACHE=/modules --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/tests \
		--env OMP_NUM_THREADS=2 --env OPENBLAS_NUM_THREADS=2 --env MKL_NUM_THREADS=2 \
		--env TORCHINDUCTOR_CACHE_DIR=/tmp/torchinductor \
		--mount type=bind,src="$(MOLFORMER_LOCK)",dst=/input/molformer.lock.toml,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools/materialize_molformer_cache.py",dst=/opt/materialize.py,readonly \
		--mount type=bind,src="$$cache_dir",dst=/cache,readonly \
		--mount type=bind,src="$$checkpoint_dir",dst=/checkpoint,readonly \
		--mount type=bind,src="$$stage/socket",dst=/run/secs/worker \
		--entrypoint /bin/sh "$$cpu_image" \
		-c 'python -P /opt/materialize.py --verify-only --lock /input/molformer.lock.toml --output /cache && mkdir -m 700 /tmp/native-scratch /tmp/native-status && printf "device = \"cpu\"\nmock_index = true\n" > /run/config/worker/worker.toml && chmod 600 /run/config/worker/worker.toml && exec python -I -m provider_core.runner --role secs --socket /run/secs/worker/worker.sock --scratch /tmp/native-scratch --status-directory /tmp/native-status --owner-session-lifetime --source-cache --startup-seconds 2 --terminate-seconds 2 --kill-seconds 2 --cleanup-seconds 2 -- python -I -B -m provider_core.process_worker' >/dev/null
	controller_started=1
	if $(DOCKER) run --cidfile "$$stage/controller.cid" --init --pull never --network none --read-only \
		--user "$$controller_user" --cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 1 --memory 512m --memory-swap 512m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/e2e/test_provider_e2e.py",dst=/tests/e2e/test_provider_e2e.py,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/e2e/tls_fixture.py",dst=/tests/e2e/tls_fixture.py,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tests/fixtures",dst=/fixtures,readonly \
		--mount type=bind,src="$$stage/socket",dst=/run/secs/worker,readonly \
		--mount type=bind,src="$$stage/state",dst=/state \
		--entrypoint python "$$provider_image" \
		-m unittest discover -v -s /tests/e2e -p test_provider_e2e.py > "$$run/logs/stdout.log" 2> "$$run/logs/stderr.log"; then test_status=0; else test_status=$$?; fi
	printf '%s\n' "$$test_status" > "$$stage/test-exit-status"
	if ! cat "$$run/logs/stdout.log"; then printf 'Could not replay test stdout; retained in %s\n' "$$run/logs/stdout.log" >&2; fi
	if ! cat "$$run/logs/stderr.log" >&2; then printf 'Could not replay test stderr; retained in %s\n' "$$run/logs/stderr.log" >&2; fi
	exit "$$test_status"
