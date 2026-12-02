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
	# Stage beside the destination so publication is a same-filesystem rename.
	stage=$$(mktemp -d --tmpdir="$$cache_parent" .molformer.XXXXXXXX)
	source tools/retain_uncertain_stage.sh
	secs_engine_active=1
	trap 'retain_uncertain_stage "$$stage"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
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
	begin_retained_engine "$$stage"
	secs_acquire online "$$packages_image" grants application
	secs_engine_active=0
	chmod 0755 "$$stage"
	rm -rf "$$cache_path"
	mv -T "$$stage" "$$cache_path"
	trap - EXIT
	retire_images_after_operation "$(REPOSITORY_ROOT)"
