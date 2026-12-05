override MOLFORMER_CACHE := $(REPOSITORY_ROOT)/cache/molformer
override MOLFORMER_LOCK := $(REPOSITORY_ROOT)/molformer.lock.toml

.PHONY: molformer/cache
molformer/cache:
	@$(provider_inputs)
	route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN")
	source "$(provider_tools)/container_operation.sh"
	operation_begin --exclusive "$(REPOSITORY_ROOT)" prepare-model molformer cache.json
	run=$$operation_record_run
	mkdir -m 700 "$$run/outputs"
	operation_call 'capture MolFormer recipe' untimed stdio python3 -I -S -B \
		"$(provider_tools)/image_build.py" source "$(REPOSITORY_ROOT)" "$$run" molformer.lock.toml tools/materialize_molformer_cache.py
	operation_metadata "$$run/inputs/image.id" image inspect --format '{{.Id}}' secs-repro/packages-cpu:local
	image=$$(< "$$run/inputs/image.id")
	grants=(--init --read-only --cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 256m --memory-swap 256m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m --env HF_HUB_DISABLE_TELEMETRY=1 \
		--mount "type=bind,src=$$run/inputs/repository/molformer.lock.toml,dst=/input/molformer.lock.toml,readonly" \
		--mount "type=bind,src=$$run/inputs/repository/tools/materialize_molformer_cache.py,dst=/opt/materialize.py,readonly" \
		--mount "type=bind,src=$$run/outputs,dst=/output" --entrypoint python)
	operation_call --controller --acquisition-receipt "$$run/logs/acquisition.retired" \
		'acquire MolFormer cache' untimed stdio bash "$(provider_tools)/acquire.sh" \
		"$$NMR_SELECTED_DOCKER_ENDPOINT" "$$image" "$$route" \
		--retired-receipt "$$run/logs/acquisition.retired" "$${grants[@]}" -- \
		-P /opt/materialize.py --lock /input/molformer.lock.toml --output /output
	mkdir -p -- "$(dir $(MOLFORMER_CACHE))"
	[[ $$(stat -c %d "$$run/outputs") == $$(stat -c %d "$(dir $(MOLFORMER_CACHE))") ]] || { printf '%s\n' 'Cache publication requires the same filesystem.' >&2; exit 2; }
	chmod 0755 "$$run/outputs"
	# Existing domain materialization admits the complete pinned cache first.
	rm -rf -- "$(MOLFORMER_CACHE)"
	mv -T -- "$$run/outputs" "$(MOLFORMER_CACHE)"
	printf '{"cache":"cache/molformer"}\n' > "$$run/cache.json"
