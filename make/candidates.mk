CANDIDATE_SPEC := $(CHECKPOINT_DIRECTORY)/candidates.toml
CANDIDATE_DIRECTORY := $(CHECKPOINT_DIRECTORY)/candidates
CANDIDATE_CPUS ?= 8
CANDIDATE_MEMORY ?= 40g

.PHONY: candidates
candidates: private export ARCHIVE_INPUT := $(if $(filter command line,$(origin ARCHIVE)),$(value ARCHIVE),)
candidates: private export ARCHIVE_URL_INPUT := $(if $(filter command line,$(origin ARCHIVE_URL)),$(value ARCHIVE_URL),)
candidates: private export CANDIDATE_GPU_INPUT := $(value CANDIDATE_GPU)
candidates: private export CANDIDATE_CPUS_INPUT := $(value CANDIDATE_CPUS)
candidates: private export CANDIDATE_MEMORY_INPUT := $(value CANDIDATE_MEMORY)
candidates: private export CANDIDATE_DTYPE_INPUT := $(value CANDIDATE_DTYPE)
candidates:
	@$(provider_inputs)
	profile=$$(choose PROFILE)
	case $$profile in packages-cpu) device=cpu; dtype=$${CANDIDATE_DTYPE_INPUT:-float32}; gpu=();; \
		packages-gpu) device=cuda:0; dtype=$${CANDIDATE_DTYPE_INPUT:-bfloat16}; \
		[[ $$CANDIDATE_GPU_INPUT =~ ^GPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$$ ]] || { printf '%s\n' 'Select CANDIDATE_GPU=GPU-<uuid>.' >&2; exit 2; }; \
		gpu=(--gpus "device=$$CANDIDATE_GPU_INPUT");; \
		*) printf '%s\n' 'Candidate construction requires PROFILE=packages-cpu or packages-gpu.' >&2; exit 2;; esac
	[[ $$device != cpu || -z $$CANDIDATE_GPU_INPUT ]] || { printf '%s\n' 'CANDIDATE_GPU does not apply to the CPU recipe.' >&2; exit 2; }
	case $$dtype in float32|bfloat16) ;; *) printf '%s\n' 'Select float32 or bfloat16 compute.' >&2; exit 2;; esac
	[[ -z $$ARCHIVE_INPUT || -z $$ARCHIVE_URL_INPUT ]] || { printf '%s\n' 'ARCHIVE and ARCHIVE_URL are alternatives.' >&2; exit 2; }
	route=none
	if [[ -z $$ARCHIVE_INPUT ]]; then route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); fi
	source "$(provider_tools)/container_operation.sh"
	operation_begin --exclusive "$(REPOSITORY_ROOT)" candidates "$$profile" candidates.json
	run=$$operation_record_run
	checkpoint=$$(realpath -e -- "$(CHECKPOINT_DIRECTORY)")
	cache=$$(realpath -e -- "$(MOLFORMER_CACHE)")
	[[ ! -e "$(CANDIDATE_DIRECTORY)" && ! -L "$(CANDIDATE_DIRECTORY)" ]] || { printf '%s\n' 'Candidate bundle already exists.' >&2; exit 2; }
	mkdir -m 700 "$$run/outputs"
	operation_call 'capture candidate recipe' untimed stdio python3 -I -S -B \
		"$(provider_tools)/image_build.py" source "$(REPOSITORY_ROOT)" "$$run" \
		tools/extract_checkpoint.py tools/build_candidate_index.py tools/materialize_molformer_cache.py \
		"$(CANDIDATE_SPEC)" "$(CHECKPOINT_DIRECTORY)/checkpoint.toml" molformer.lock.toml \
		make/bootstrap/acquisition/acquisition_tool/__init__.py make/bootstrap/acquisition/acquisition_tool/adapters
	operation_metadata "$$run/inputs/image.id" image inspect --format '{{.Id}}' "secs-repro/$$profile:local"
	image=$$(< "$$run/inputs/image.id")
	operation_host_identity "$(REPOSITORY_ROOT)/make/bootstrap/acquisition" "$$image" python "$(HOST_UID)" "$(HOST_GID)"
	grants=(--init --pull never --read-only --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 512 \
		--cpus "$$CANDIDATE_CPUS_INPUT" --memory "$$CANDIDATE_MEMORY_INPUT" --memory-swap "$$CANDIDATE_MEMORY_INPUT" "$${gpu[@]}" \
		--tmpfs /scratch:rw,noexec,nosuid,nodev,size=2g --tmpfs /modules:rw,noexec,nosuid,nodev,size=128m --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1g \
		--env HF_HUB_OFFLINE=1 --env TRANSFORMERS_OFFLINE=1 --env HF_HUB_CACHE=/cache/hub --env HF_MODULES_CACHE=/modules \
		--env PYTHONDONTWRITEBYTECODE=1 --mount "type=bind,src=$$checkpoint,dst=/checkpoint,readonly" \
		--env PYTHONPATH=/shared --mount "type=bind,src=$$run/inputs/repository/make/bootstrap/acquisition/acquisition_tool,dst=/shared/acquisition_tool,readonly" \
		--mount "type=bind,src=$$cache,dst=/cache,readonly" --mount "type=bind,src=$$run/inputs/repository,dst=/recipe,readonly" \
		--mount "type=bind,src=$$run/inputs,dst=/captured,readonly" \
		--mount "type=bind,src=$$run/outputs,dst=/output" --entrypoint /bin/bash)
	source_arguments=(); kind=configured
	if [[ -n $$ARCHIVE_INPUT ]]; then \
		archive=$$(realpath -e -- "$$ARCHIVE_INPUT"); grants+=(--mount "type=bind,src=$$archive,dst=/archive/input.tar.gz,readonly"); \
		source_arguments=(--archive /archive/input.tar.gz); kind=local; \
	elif [[ -n $$ARCHIVE_URL_INPUT ]]; then source_arguments=(--url "$$ARCHIVE_URL_INPUT"); kind=override; fi
	if [[ $$route != none ]]; then \
		mkdir -m 700 "$$run/inputs/source"; \
		operation_metadata "$$run/inputs/extractor.id" image inspect --format '{{.Id}}' secs-repro/checkpoint-extractor:local; \
		extractor=$$(< "$$run/inputs/extractor.id"); \
		operation_call --controller --acquisition-receipt "$$run/logs/acquisition.retired" 'acquire admitted candidate member' untimed stdio \
			bash "$(provider_tools)/acquire.sh" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$extractor" "$$route" \
			--retired-receipt "$$run/logs/acquisition.retired" --init --read-only --cap-drop ALL --security-opt no-new-privileges:true \
			--pids-limit 64 --cpus 1 --memory 2304m --memory-swap 2304m --tmpfs /scratch:rw,noexec,nosuid,nodev,size=2g \
			--mount "type=bind,src=$$run/inputs/repository,dst=/recipe,readonly" --mount "type=bind,src=$$run/inputs/source,dst=/output" \
			--entrypoint /bin/bash -- -euo pipefail -c 'exec python -P /recipe/tools/extract_checkpoint.py \
			--spec /recipe/$(CHECKPOINT_DIRECTORY)/checkpoint.toml --member-spec /recipe/$(CANDIDATE_SPEC) --scratch-directory /scratch "$$@" > /output/source.parquet' \
			extract "$${source_arguments[@]}"; \
	fi
	application=(-euo pipefail -c 'python -P /recipe/tools/materialize_molformer_cache.py --verify-only --lock /recipe/molformer.lock.toml --output /cache; \
		kind=$$1; device=$$2; dtype=$$3; threads=$$4; image=$$5; route=$$6; shift 6; \
		if [[ $$route == none ]]; then python -P /recipe/tools/extract_checkpoint.py --spec /recipe/$(CHECKPOINT_DIRECTORY)/checkpoint.toml --member-spec /recipe/$(CANDIDATE_SPEC) --scratch-directory /scratch "$$@"; else cat /captured/source/source.parquet; fi | \
		python -P /recipe/tools/build_candidate_index.py --archive-spec /recipe/$(CHECKPOINT_DIRECTORY)/checkpoint.toml --candidate-spec /recipe/$(CANDIDATE_SPEC) \
		--checkpoint-manifest /checkpoint/manifest.json --molformer-lock /recipe/molformer.lock.toml --scratch-directory /scratch \
		--output-directory /output --source-kind "$$kind" --device "$$device" --compute-dtype "$$dtype" --threads "$$threads" --package-image-id "$$image"' \
		candidate-builder "$$kind" "$$device" "$$dtype" "$$CANDIDATE_CPUS_INPUT" "$$image" "$$route" "$${source_arguments[@]}")
	operation_run untimed --network none --user "$$operation_host_uid:$$operation_host_gid" "$${grants[@]}" "$$image" "$${application[@]}"
	[[ $$(stat -c %d "$$run/outputs") == $$(stat -c %d "$$checkpoint") ]] || exit 2
	chmod 0755 "$$run/outputs"
	mv -T -- "$$run/outputs" "$(CANDIDATE_DIRECTORY)"
	printf '{"directory":"%s"}\n' "$(CANDIDATE_DIRECTORY)" > "$$run/candidates.json"
