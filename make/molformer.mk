override MOLFORMER_CACHE := $(REPOSITORY_ROOT)/cache/molformer
override MOLFORMER_LOCK := $(REPOSITORY_ROOT)/molformer.lock.toml

.PHONY: molformer/cache
DOCKER_MAKE_TARGETS += molformer/cache

molformer/cache:
	@source "$(REPOSITORY_ROOT)/tools/image_operation_lock.sh"
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	@if test "$(HOST_UID)" -eq 0; then
		printf '%s\n' 'Cannot materialize the MolFormer cache as host UID 0.' >&2
		exit 2
	fi
	packages_image=$$($(DOCKER_MAKE) --no-print-directory packages/cpu/image)
	cache_path="$(MOLFORMER_CACHE)"
	cache_parent="$(dir $(MOLFORMER_CACHE))"
	mkdir -p "$$cache_parent"
	revision=$$(git rev-parse HEAD)
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation prepare-model --profile molformer --engine "$$SECS_DOCKER_ENDPOINT" --output cache.json --revision "$$revision")
	stage="$$run/inputs/cache"
	mkdir -m 700 "$$stage"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	open_artifact_log "$$run"
	[[ $$(stat -c %d "$$stage") == $$(stat -c %d "$$cache_parent") ]] || { printf '%s\n' 'Cache publication requires tmp and cache on the same filesystem.' >&2; exit 2; }
	umask 077
	source tools/acquisition.sh
	grants=(--init --read-only \
		--cap-drop ALL --security-opt no-new-privileges:true \
		--pids-limit 32 --cpus 1 --memory 256m --memory-swap 256m \
		--tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m \
		--env HF_HUB_DISABLE_TELEMETRY=1 \
		--mount type=bind,src="$(MOLFORMER_LOCK)",dst=/input/molformer.lock.toml,readonly \
		--mount type=bind,src="$(REPOSITORY_ROOT)/tools/materialize_molformer_cache.py",dst=/opt/materialize.py,readonly \
		--mount type=bind,src="$$stage",dst=/output \
		--entrypoint python)
	application=(-P /opt/materialize.py --lock /input/molformer.lock.toml --output /output)
	begin_retained_engine "$$run/inputs"
	secs_acquire online "$$packages_image" grants application
	secs_engine_active=0
	chmod 0755 "$$stage"
	rm -rf "$$cache_path"
	mv -T "$$stage" "$$cache_path"
	python3 -B -c 'import json,sys; from pathlib import Path; from tools.wheelhouse_inputs import digest; print(json.dumps({"cache":sys.argv[1],"lock_sha256":digest(Path(sys.argv[2]))}))' "$$cache_path" "$(MOLFORMER_LOCK)" > "$$run/cache.json"
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" complete "$$run"
	retire_images_after_operation "$(REPOSITORY_ROOT)"
