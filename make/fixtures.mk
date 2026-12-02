override FRONTEND_REFERENCE_LOCK := $(REPOSITORY_ROOT)/contracts/upstream/frontend_reference.json
FRONTEND_REFERENCE_REPOSITORY ?= $(abspath ../fork-of-elucidation.cheminfo.org)
override FRONTEND_BRUKER_REFERENCE_INPUT := tests/fixtures/bruker/F3697/1
override FRONTEND_BRUKER_REFERENCE_OUTPUT := tests/fixtures/frontend/F3697-1.json
override FRONTEND_JCAMP_REFERENCE_INPUT := tests/fixtures/jcamp/4-chlorobenzylamine
override FRONTEND_JCAMP_REFERENCE_OUTPUT := tests/fixtures/frontend/4-chlorobenzylamine.json
override FRONTEND_NTUPLES_REFERENCE_INPUT := tests/fixtures/jcamp/ethylvinylether
override FRONTEND_NTUPLES_REFERENCE_OUTPUT := tests/fixtures/frontend/ethylvinylether.json
override FRONTEND_REFERENCE_IMAGE_TAG := secs-repro/frontend-reference

.PHONY: fixtures/frontend-reference/base-image/pull
.PHONY: fixtures/frontend-reference/image fixtures/frontend-reference/write
.PHONY: fixtures/input/write
DOCKER_MAKE_TARGETS += fixtures/input/write fixtures/frontend-reference/base-image/pull \
	fixtures/frontend-reference/image fixtures/frontend-reference/write

fixtures/input/write:
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot write input fixtures as host UID 0.' >&2
		exit 2
	fi
	output_directory=$$(realpath -e -- tests/fixtures/input)
	revision=$$(git rev-parse HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation fixtures --profile input --engine "$$SECS_DOCKER_ENDPOINT" --output fixtures.json --revision "$$revision")
	stage="$$run/inputs/generated"
	mkdir -m 700 "$$stage"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	open_artifact_log "$$run"
	[[ $$(stat -c %d "$$stage") == $$(stat -c %d "$$output_directory") ]] || { printf '%s\n' 'Fixture publication requires tmp and fixtures on the same filesystem.' >&2; exit 2; }
	umask 077
	image=$$($(DOCKER_MAKE) --no-print-directory fixtures/frontend-reference/image)
	runtime_user=$$(python3 -B -m tools.engine_identity "$(PROVIDER_PYTHON_BASE)")
	secs_engine_active=1
	$(DOCKER) run --rm --init --pull never --network none --read-only \
		--user "$$runtime_user" \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 2 --memory 2g --memory-swap 2g \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
		--mount "type=bind,src=$$stage,dst=/output" \
		--mount "type=bind,src=$$output_directory,dst=/input,readonly" \
		--entrypoint node "$$image" /opt/reference/generate_secs_input_references.mjs
	secs_engine_active=0
	python3 -B -c 'import json,sys; from pathlib import Path; from tools.wheelhouse_inputs import digest; p=Path(sys.argv[1]); print(json.dumps({"directory":sys.argv[2],"files":[{"name":f.name,"sha256":digest(f)} for f in sorted(p.iterdir())]}))' "$$stage" "$$output_directory" > "$$run/fixtures.json"
	# A failed reference read must not publish a partly generated corpus.
	for artifact in "$$stage"/*; do mv -f -- "$$artifact" "$$output_directory/"; done
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" complete "$$run"

fixtures/frontend-reference/base-image/pull:
	reference_output=$$(python3 tools/frontend_reference_lock.py values "$(FRONTEND_REFERENCE_LOCK)")
	mapfile -t reference_values <<< "$$reference_output"
	$(DOCKER) pull "$${reference_values[0]}"

fixtures/frontend-reference/image:
	@source tools/image_operation_lock.sh
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	repository_revision=$$(git rev-parse HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation build --profile frontend-reference --engine "$$SECS_DOCKER_ENDPOINT" --output images.json --revision "$$repository_revision")
	build_context="$$run/inputs/build"
	frontend_context="$$run/inputs/frontend"
	mkdir -m 700 "$$build_context" "$$frontend_context"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	open_artifact_log "$$run"
	umask 077
	install -D -m 0644 "$(FRONTEND_REFERENCE_LOCK)" "$$build_context/contracts/upstream/frontend_reference.json"
	install -D -m 0644 containers/frontend-reference/Dockerfile "$$build_context/containers/frontend-reference/Dockerfile"
	install -D -m 0644 containers/frontend-reference/Dockerfile.dockerignore "$$build_context/containers/frontend-reference/Dockerfile.dockerignore"
	install -D -m 0644 tools/generate_frontend_reference.ts "$$build_context/tools/generate_frontend_reference.ts"
	install -D -m 0644 tools/generate_secs_input_references.mjs "$$build_context/tools/generate_secs_input_references.mjs"
	reference_output=$$(python3 tools/frontend_reference_lock.py values "$$build_context/contracts/upstream/frontend_reference.json")
	mapfile -t reference_values <<< "$$reference_output"
	node_image=$${reference_values[0]}
	revision=$${reference_values[1]}
	reference_lock_id=$$(python3 tools/frontend_reference_lock.py id "$$build_context/contracts/upstream/frontend_reference.json")
	git -C "$(FRONTEND_REFERENCE_REPOSITORY)" archive \
		"$$revision" package.json package-lock.json src \
		| tar -x -C "$$frontend_context"
	frontend_reference_build_id=$$(python3 tools/frontend_reference_lock.py producer-id frontend "$$build_context")
	input_reference_build_id=$$(python3 tools/frontend_reference_lock.py producer-id input "$$build_context")
	image_id=$$(python3 tools/frontend_reference_lock.py image-id "$$build_context")
	secs_engine_active=1
	$(DOCKER) build --quiet --network default --pull=false --iidfile "$$build_context/image-id" \
		--build-arg NODE_IMAGE="$$node_image" \
		--build-arg REFERENCE_BUILD_ID="$$frontend_reference_build_id" \
		--build-arg REFERENCE_LOCK_ID="$$reference_lock_id" \
		--build-arg INPUT_REFERENCE_BUILD_ID="$$input_reference_build_id" \
		--build-context "frontend=$$frontend_context" \
		--file "$$build_context/containers/frontend-reference/Dockerfile" \
		--tag "$(FRONTEND_REFERENCE_IMAGE_TAG):inputs-$${image_id#sha256:}" \
		"$$build_context"
	secs_engine_active=0
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" publish "$$run" --image-id-file "$$build_context/image-id" --tag "$(FRONTEND_REFERENCE_IMAGE_TAG):inputs-$${image_id#sha256:}"

fixtures/frontend-reference/write:
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot write frontend fixtures as host UID 0.' >&2
		exit 2
	fi
	output_directory=$$(realpath -e -- "$(dir $(FRONTEND_BRUKER_REFERENCE_OUTPUT))")
	revision=$$(git rev-parse HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation fixtures --profile frontend --engine "$$SECS_DOCKER_ENDPOINT" --output fixtures.json --revision "$$revision")
	stage="$$run/inputs/generated"
	mkdir -m 700 "$$stage"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	open_artifact_log "$$run"
	[[ $$(stat -c %d "$$stage") == $$(stat -c %d "$$output_directory") ]] || { printf '%s\n' 'Fixture publication requires tmp and fixtures on the same filesystem.' >&2; exit 2; }
	umask 077
	stage=$$(realpath -e -- "$$stage")
	image=$$($(DOCKER_MAKE) --no-print-directory fixtures/frontend-reference/image)
	runtime_user=$$(python3 -B -m tools.engine_identity "$(PROVIDER_PYTHON_BASE)")
	reference_container=(--rm --init --pull never --network none --read-only \
		--user "$$runtime_user" \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 64 --cpus 2 --memory 2g --memory-swap 2g \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
		--mount "type=bind,src=$$stage,dst=/output")
	secs_engine_active=1
	$(DOCKER) run "$${reference_container[@]}" \
		--mount "type=bind,src=$(REPOSITORY_ROOT)/$(FRONTEND_BRUKER_REFERENCE_INPUT),dst=/input,readonly" \
		"$$image" \
		--input /input \
		--output "/output/$(notdir $(FRONTEND_BRUKER_REFERENCE_OUTPUT))" \
		--path-prefix F3697/1
	$(DOCKER) run "$${reference_container[@]}" \
		--mount "type=bind,src=$(REPOSITORY_ROOT)/$(FRONTEND_JCAMP_REFERENCE_INPUT),dst=/input,readonly" \
		"$$image" \
		--input /input \
		--output "/output/$(notdir $(FRONTEND_JCAMP_REFERENCE_OUTPUT))" \
		--path-prefix 4-chlorobenzylamine
	$(DOCKER) run "$${reference_container[@]}" \
		--mount "type=bind,src=$(REPOSITORY_ROOT)/$(FRONTEND_NTUPLES_REFERENCE_INPUT),dst=/input,readonly" \
		"$$image" \
		--input /input \
		--output "/output/$(notdir $(FRONTEND_NTUPLES_REFERENCE_OUTPUT))" \
		--path-prefix ethylvinylether
	secs_engine_active=0
	python3 -B -c 'import json,sys; from pathlib import Path; from tools.wheelhouse_inputs import digest; p=Path(sys.argv[1]); print(json.dumps({"directory":sys.argv[2],"files":[{"name":f.name,"sha256":digest(f)} for f in sorted(p.iterdir())]}))' "$$stage" "$$output_directory" > "$$run/fixtures.json"
	# Every conversion must succeed before any pinned reference is published.
	mv -f "$$stage/$(notdir $(FRONTEND_BRUKER_REFERENCE_OUTPUT))" "$(FRONTEND_BRUKER_REFERENCE_OUTPUT)"
	mv -f "$$stage/$(notdir $(FRONTEND_JCAMP_REFERENCE_OUTPUT))" "$(FRONTEND_JCAMP_REFERENCE_OUTPUT)"
	mv -f "$$stage/$(notdir $(FRONTEND_NTUPLES_REFERENCE_OUTPUT))" "$(FRONTEND_NTUPLES_REFERENCE_OUTPUT)"
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" complete "$$run"
