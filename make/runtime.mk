# The same operator selection and lifecycle entrypoints as Chef/Mol/Magnet.
override export REPRO_EXPLICIT_INPUTS := $(foreach name,DOCKER_CONTEXT DEPLOYMENT,$(if $(filter command line,$(origin $(name))),$(name)))
override export REPRO_DOCKER_CONTEXT := $(value DOCKER_CONTEXT)
override export REPRO_DEPLOYMENT := $(value DEPLOYMENT)
unexport DEPLOYMENT
.PHONY: up down config status logs
up down config status logs:
	@test "$(HOST_UID)" -ne 0 -a "$(HOST_GID)" -ne 0 || { printf '%s\n' 'Run SECS runtime operations as a non-root operator.' >&2; exit 2; }
	source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"
	deployment=$$(choose DEPLOYMENT '$(notdir $(patsubst %/,%,$(wildcard deployments/*/)))')
	select_docker
	python3 -B make/runtime.py "$@" --host "$$docker_host" --deployment "$$deployment"
