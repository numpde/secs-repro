override FRONTEND_REFERENCE_LOCK := $(REPOSITORY_ROOT)/contracts/upstream/frontend_reference.json
override FRONTEND_BRUKER_REFERENCE_INPUT := tests/fixtures/bruker/F3697/1
override FRONTEND_BRUKER_REFERENCE_OUTPUT := tests/fixtures/frontend/F3697-1.json
override FRONTEND_JCAMP_REFERENCE_INPUT := tests/fixtures/jcamp/4-chlorobenzylamine
override FRONTEND_JCAMP_REFERENCE_OUTPUT := tests/fixtures/frontend/4-chlorobenzylamine.json
override FRONTEND_NTUPLES_REFERENCE_INPUT := tests/fixtures/jcamp/ethylvinylether
override FRONTEND_NTUPLES_REFERENCE_OUTPUT := tests/fixtures/frontend/ethylvinylether.json
override FRONTEND_REFERENCE_IMAGE_TAG := secs-repro/frontend-reference

.PHONY: fixtures/frontend-reference/prepare fixtures/frontend-reference/write fixtures/input/write
fixtures/frontend-reference/prepare:
	@$(provider_inputs); route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); \
	exec bash make/frontend-reference.sh "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$route"

fixtures/frontend-reference/write fixtures/input/write:
	@$(provider_inputs)
	source "$(provider_tools)/container_operation.sh"
	operation_begin --exclusive "$(REPOSITORY_ROOT)" fixtures '$(@F)' fixtures.json
	run=$$operation_record_run
	mkdir -m 700 "$$run/outputs"
	operation_metadata "$$run/inputs/image.id" image inspect --format '{{.Id}}' "$(FRONTEND_REFERENCE_IMAGE_TAG):local"
	image=$$(< "$$run/inputs/image.id")
	operation_host_identity "$(REPOSITORY_ROOT)/make/bootstrap/acquisition" \
		docker.io/library/python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d \
		/usr/local/bin/python "$(HOST_UID)" "$(HOST_GID)"
	grants=(--init --pull never --network none --read-only --user "$$operation_host_uid:$$operation_host_gid" \
		--cap-drop ALL --security-opt no-new-privileges:true --pids-limit 64 --cpus 2 --memory 2g --memory-swap 2g \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
		--mount "type=bind,src=$$run/outputs,dst=/output")
	if [[ '$@' == fixtures/input/write ]]; then
		output_directory=$$(realpath -e -- tests/fixtures/input)
		operation_run untimed "$${grants[@]}" --entrypoint node \
			--mount "type=bind,src=$$output_directory,dst=/input,readonly" \
			"$$image" /opt/reference/generate_secs_input_references.mjs
		[[ $$(stat -c %d "$$run/outputs") == $$(stat -c %d "$$output_directory") ]] || exit 2
		for artifact in "$$run/outputs"/*; do mv -f -- "$$artifact" "$$output_directory/"; done
	else
		output_directory=$$(realpath -e -- "$(dir $(FRONTEND_BRUKER_REFERENCE_OUTPUT))")
		operation_run untimed "$${grants[@]}" \
			--mount "type=bind,src=$(REPOSITORY_ROOT)/$(FRONTEND_BRUKER_REFERENCE_INPUT),dst=/input,readonly" \
			"$$image" --input /input --output /output/$(notdir $(FRONTEND_BRUKER_REFERENCE_OUTPUT)) --path-prefix F3697/1
		operation_run untimed "$${grants[@]}" \
			--mount "type=bind,src=$(REPOSITORY_ROOT)/$(FRONTEND_JCAMP_REFERENCE_INPUT),dst=/input,readonly" \
			"$$image" --input /input --output /output/$(notdir $(FRONTEND_JCAMP_REFERENCE_OUTPUT)) --path-prefix 4-chlorobenzylamine
		operation_run untimed "$${grants[@]}" \
			--mount "type=bind,src=$(REPOSITORY_ROOT)/$(FRONTEND_NTUPLES_REFERENCE_INPUT),dst=/input,readonly" \
			"$$image" --input /input --output /output/$(notdir $(FRONTEND_NTUPLES_REFERENCE_OUTPUT)) --path-prefix ethylvinylether
		[[ $$(stat -c %d "$$run/outputs") == $$(stat -c %d "$$output_directory") ]] || exit 2
		# Publish only after every scientific conversion has succeeded.
		for artifact in "$$run/outputs"/*; do mv -f -- "$$artifact" "$$output_directory/"; done
	fi
	printf '{"directory":"%s"}\n' "$$output_directory" > "$$run/fixtures.json"
