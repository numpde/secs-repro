.PHONY: wheelhouse/tool wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check
unexport PROFILE
DOCKER_MAKE_TARGETS += wheelhouse/tool wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check

wheelhouse/tool:
	@$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool

wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check: private export SECS_WHEELHOUSE_PROFILE := $(value PROFILE)
wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check: private export SECS_WHEELHOUSE_PROFILE_ORIGIN := $(origin PROFILE)
wheelhouse/prepare wheelhouse/lock wheelhouse/acquire wheelhouse/check:
	@source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"
	REPRO_EXPLICIT_INPUTS=
	if [[ $$SECS_WHEELHOUSE_PROFILE_ORIGIN == 'command line' ]]; then REPRO_EXPLICIT_INPUTS=PROFILE; fi
	REPRO_PROFILE=$$SECS_WHEELHOUSE_PROFILE
	SECS_WHEELHOUSE_PROFILE=$$(choose PROFILE 'provider native packages-cpu packages-gpu')
	source tools/image_operation_lock.sh
	hold_image_operation_lock "$(REPOSITORY_ROOT)"
	source tools/wheelhouse_selection.sh
	select_wheelhouse
	$(DOCKER_MAKE) --no-print-directory provider/wheelhouse/tool WHEELHOUSE="$$wheelhouse_directory"
	revision=$$(git -C "$(REPOSITORY_ROOT)" rev-parse --verify HEAD)
	operation='$(@F)'
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation "$$operation" --profile "$$SECS_WHEELHOUSE_PROFILE" --engine "$$SECS_DOCKER_ENDPOINT" --wheelhouse "$$wheelhouse_directory" --output wheelhouse.json --revision "$$revision")
	stage="$$run/inputs/wheelhouse"
	source tools/retain_uncertain_stage.sh
	secs_engine_active=0
	trap 'retain_artifact_run "$$run"' EXIT
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
	mkdir -m 700 "$$stage"
	umask 077
	open_artifact_log "$$run"
	source tools/wheelhouse.sh
	if [[ "$@" == wheelhouse/lock || "$@" == wheelhouse/prepare ]]; then
		capture_wheelhouse "$$SECS_WHEELHOUSE_PROFILE" "$$stage/input" --locking
	else
		capture_wheelhouse "$$SECS_WHEELHOUSE_PROFILE" "$$stage/input"
	fi
	case "$@" in
		wheelhouse/prepare)
			python3 -c 'import sys,tomllib; p=tomllib.load(open(sys.argv[1],"rb")); print("\n".join(name for name, source in p["tool"]["wheelhouse"].get("sources",{}).items() if isinstance(source,dict) and "wheel" in source), end="")' "$$stage/input/pyproject.toml" > "$$stage/exact-packages.txt"
			mapfile -t exact_packages < "$$stage/exact-packages.txt"
			index=0
			for package in "$${exact_packages[@]}"; do
				wheelhouse_run "$(PYTHON_BASE)" "$$stage/input" online '' acquire --project /input/pyproject.toml --package "$$package" --pool /pool > "$$stage/result-$$index.json"
				cat "$$stage/result-$$index.json"
				index=$$((index+1))
			done ;;
		wheelhouse/lock)
			image=$$($(DOCKER_MAKE) --no-print-directory packages/lock-image)
			wheelhouse_run "$$image" "$$stage/input" online ,readonly lock --project /input/pyproject.toml --pool /pool --lock /output/wheelhouse.lock > "$$stage/result-0.json"
			cat "$$stage/result-0.json"
			python3 -B tools/wheelhouse_inputs.py publish "$$stage/input" --repository "$(REPOSITORY_ROOT)" --profile "$$SECS_WHEELHOUSE_PROFILE" > "$$stage/published-lock.json" ;;
		wheelhouse/acquire)
			wheelhouse_run "$(PYTHON_BASE)" "$$stage/input" online '' acquire --lock /input/wheelhouse.lock --pool /pool > "$$stage/result-0.json"
			cat "$$stage/result-0.json" ;;
		wheelhouse/check)
			wheelhouse_run "$(PYTHON_BASE)" "$$stage/input" offline ,readonly check --lock /input/wheelhouse.lock --pool /pool > "$$stage/result-0.json"
			cat "$$stage/result-0.json" ;;
	esac
	python3 -B tools/wheelhouse_inputs.py result "$$stage" --operation "$$operation" > "$$run/wheelhouse.json"
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" complete "$$run"
