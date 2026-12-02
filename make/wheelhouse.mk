.PHONY: wheelhouse/tool wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check
unexport PROFILE
DOCKER_MAKE_TARGETS += wheelhouse/tool wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check

wheelhouse/tool:
	@$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool

wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check: private export SECS_WHEELHOUSE_PROFILE := $(value PROFILE)
wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check: private export SECS_WHEELHOUSE_PROFILE_ORIGIN := $(origin PROFILE)
wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check:
	@source make/operator.sh
	REPRO_EXPLICIT_INPUTS=
	if [[ $$SECS_WHEELHOUSE_PROFILE_ORIGIN == 'command line' ]]; then REPRO_EXPLICIT_INPUTS=PROFILE; fi
	REPRO_PROFILE=$$SECS_WHEELHOUSE_PROFILE
	SECS_WHEELHOUSE_PROFILE=$$(choose PROFILE 'provider native packages-cpu packages-gpu')
	source tools/image_operation_lock.sh
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool WHEELHOUSE="$$wheelhouse_directory"
	stage=$$(mktemp -d /tmp/secs-wheelhouse.XXXXXXXX)
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_uncertain_stage "$$stage"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	source tools/wheelhouse.sh
	if [[ "$@" == wheelhouse/lock || "$@" == wheelhouse/prepare ]]; then
		capture_wheelhouse "$$SECS_WHEELHOUSE_PROFILE" "$$stage/input" --locking
	else
		capture_wheelhouse "$$SECS_WHEELHOUSE_PROFILE" "$$stage/input"
	fi
	case "$@" in
		wheelhouse/prepare)
			mapfile -t exact_packages < <(python3 -c 'import sys,tomllib; p=tomllib.load(open(sys.argv[1],"rb")); print("\n".join(name for name, source in p["tool"]["wheelhouse"].get("sources",{}).items() if isinstance(source,dict) and "wheel" in source), end="")' "$$stage/input/pyproject.toml")
			for package in "$${exact_packages[@]}"; do
				wheelhouse_run "$(PYTHON_BASE)" "$$stage/input" online '' acquire --project /input/pyproject.toml --package "$$package" --pool /pool
			done ;;
		wheelhouse/lock)
			image=$$($(DOCKER_MAKE) --no-print-directory packages/lock-image)
			wheelhouse_run "$$image" "$$stage/input" online ,readonly lock --project /input/pyproject.toml --pool /pool --lock /output/wheelhouse.lock
			python3 -B tools/wheelhouse_inputs.py publish "$$stage/input" --repository "$(REPOSITORY_ROOT)" --profile "$$SECS_WHEELHOUSE_PROFILE" ;;
		wheelhouse/acquire)
			wheelhouse_run "$(PYTHON_BASE)" "$$stage/input" online '' acquire --lock /input/wheelhouse.lock --pool /pool ;;
		wheelhouse/check)
			wheelhouse_run "$(PYTHON_BASE)" "$$stage/input" offline ,readonly check --lock /input/wheelhouse.lock --pool /pool ;;
	esac
