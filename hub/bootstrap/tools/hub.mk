# Included by the repository Makefile after declaring REPOSITORY_ROOT and its
# domain variables. Inputs remain literal data until the shared shell owner reads
# them; no profile roster, engine, route or wheel pool is selected by default.
ifndef REPOSITORY_ROOT
$(error Set REPOSITORY_ROOT before including the shared provider fragment)
endif
override hub_bootstrap := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/..)
# Make's parse-time shells retain its original environment. Remove Bash's
# startup hook before Bash starts, and exclude automatic remote rc-file loading.
override SHELL := /usr/bin/env
override owned_bash_arguments := -u BASH_ENV /bin/bash --norc
override .SHELLFLAGS := $(owned_bash_arguments) $(hub_bootstrap)/acquisition_tool/maintain_source.sh shell $(REPOSITORY_ROOT)
override provider_tools := $${HUB_RELEASE_ROOT}/tools
override hub_python := $${HUB_RELEASE_ROOT}/hub
override export HUB_CHECKOUT_ROOT := $(REPOSITORY_ROOT)
override export HUB_RELEASE_PIN := $(file <$(REPOSITORY_ROOT)/hub/release.json)
override export HUB_ARCHIVE_INPUT := $(if $(filter command line,$(origin ARCHIVE)),$(value ARCHIVE))
override export HUB_REMOVE_INPUT := $(if $(filter command line,$(origin RELEASE_SHA)),$(value RELEASE_SHA))
override export HUB_VERSION_INPUT := $(if $(filter command line,$(origin VERSION)),$(value VERSION))
override export REPRO_EXPLICIT_INPUTS := $(foreach name,PROFILE WHEELHOUSE DEPLOYMENT STAGE UPGRADE_PACKAGE DEBIAN_SNAPSHOT TEST_SUITE,$(if $(filter command line,$(origin $(name))),$(name)))
override export REPRO_PROFILE := $(value PROFILE)
override export REPRO_WHEELHOUSE := $(if $(filter command line,$(origin WHEELHOUSE)),$(value WHEELHOUSE))
override export REPRO_DEPLOYMENT := $(value DEPLOYMENT)
override export REPRO_STAGE := $(value STAGE)
override export REPRO_DEBIAN_SNAPSHOT := $(value DEBIAN_SNAPSHOT)
override export REPRO_UPGRADE_PACKAGE := $(value UPGRADE_PACKAGE)
override export REPRO_TEST_SUITE := $(value TEST_SUITE)
override export REPRO_RECOVERY_RUN := $(if $(filter command line,$(origin RUN)),$(value RUN))
override export REPRO_TEST_PATTERN := $(if $(filter command line,$(origin TEST_PATTERN)),$(value TEST_PATTERN),test*.py)
override export REPRO_TEST_WORKERS := $(if $(filter command line,$(origin TEST_WORKERS)),$(value TEST_WORKERS),4)
override export DOCKER_CONTEXT_INPUT := $(value DOCKER_CONTEXT)
override export DOCKER_CONTEXT_INPUT_ORIGIN := $(origin DOCKER_CONTEXT)
override export NETWORK_INTERFACE_INPUT := $(if $(filter command line,$(origin NETWORK_INTERFACE)),$(value NETWORK_INTERFACE))
override export NETWORK_INTERFACE_INPUT_ORIGIN := $(origin NETWORK_INTERFACE)
unexport PROFILE WHEELHOUSE DEPLOYMENT STAGE UPGRADE_PACKAGE DEBIAN_SNAPSHOT TEST_SUITE TEST_PATTERN TEST_WORKERS DOCKER_CONTEXT NETWORK_INTERFACE NMR_SELECTED_DOCKER_ENDPOINT ARCHIVE RELEASE_SHA VERSION RUN

# Cold commands use only the checked-in bootstrap. Every other recipe, including
# Make's shell-based discovery, authenticates and leases its pinned host release.
.PHONY: hub/setup hub/update packages/tool/update hub/import hub/verify hub/bootstrap/update hub/remove hub/tmp/clean
help hub/setup hub/update packages/tool/update hub/import hub/verify hub/bootstrap/update hub/remove hub/tmp/clean: override SHELL := /usr/bin/env
help hub/setup hub/update packages/tool/update hub/import hub/verify hub/bootstrap/update hub/remove hub/tmp/clean: override .SHELLFLAGS := $(owned_bash_arguments) -eu -o pipefail -c
hub/setup: ## Download and install the pinned shared tools using this host's network settings.
	@exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" setup --root "$(REPOSITORY_ROOT)"
hub/update: ## Adopt VERSION from verified public metadata, including its generated bootstrap.
	@[[ -n $$HUB_VERSION_INPUT ]] || { printf '%s\n' 'Supply VERSION=X.Y.Z on the make command line.' >&2; exit 2; }; \
	exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" update --root "$(REPOSITORY_ROOT)" --version "$$HUB_VERSION_INPUT" --kind hub
packages/tool/update: ## Generate the Tool descriptor from published VERSION checksums; no build profile or engine is needed.
	@[[ -n $$HUB_VERSION_INPUT ]] || { printf '%s\n' 'Supply VERSION=X.Y.Z on the make command line.' >&2; exit 2; }; \
	exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" update --root "$(REPOSITORY_ROOT)" --version "$$HUB_VERSION_INPUT" --kind tool
hub/import: ## Install the pinned shared tools from an explicit offline ARCHIVE.
	@[[ -n $$HUB_ARCHIVE_INPUT ]] || { printf '%s\n' 'Supply ARCHIVE on the make command line.' >&2; exit 2; }; \
	exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" setup-import --root "$(REPOSITORY_ROOT)" --archive "$$HUB_ARCHIVE_INPUT"
hub/verify: ## Authenticate the complete installed release against this repository's pin.
	@exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" verify --root "$(REPOSITORY_ROOT)"
hub/bootstrap/update: ## Regenerate checked-in bootstrap source from the authenticated installed release.
	@exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" bootstrap-update --root "$(REPOSITORY_ROOT)"
hub/remove: ## Remove RELEASE_SHA only when no command borrows that installed release.
	@[[ -n $$HUB_REMOVE_INPUT ]] || { printf '%s\n' 'Supply the archive SHA-256 as RELEASE_SHA on the make command line.' >&2; exit 2; }; \
	exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" remove --release "$$HUB_REMOVE_INPUT"
hub/tmp/clean: ## Clean expired host setup records with the existing retention policy.
	@exec bash "$(hub_bootstrap)/acquisition_tool/maintain_source.sh" clean

override provider_inputs := source "$(provider_tools)/operator.sh" "$(REPOSITORY_ROOT)"; source "$(provider_tools)/docker_context.sh"; select_docker_context
override provider_declaration := provider_declaration
override provider_query := python3 -I -S -B "$(hub_python)/image_build.py"
override provider_profiles := $(provider_declaration) | $(provider_query) profiles

# Ordinary operator commands:
#   Read literal selections from Make's command-line inputs.
#   Run the shared test or retirement entrypoint directly.
#   Send deployment inspection through the existing domain Compose callback.

.PHONY: packages/tool packages/prepare packages/lock packages/stage packages/apply packages/acquire packages/acquire-debian packages/check build
packages/tool: ## Acquire the declared Wheelhouse release; select PROFILE, WHEELHOUSE, DOCKER_CONTEXT and NETWORK_INTERFACE.
packages/prepare: ## Acquire exact declared source wheels before resolving an environment.
packages/lock: ## Lock Python wheels, or select DEBIAN_SNAPSHOT=YYYYMMDDThhmmssZ to lock OS packages.
packages/stage: ## Resolve and retain a complete environment for review without replacing its lock.
packages/apply: ## Apply a compatible reviewed stage; select STAGE only when needed. No wheel pool is required.
packages/acquire: ## Acquire the locked wheels and Debian archives into WHEELHOUSE.
packages/acquire-debian: ## Acquire only the locked Debian archives. Use an empty WHEELHOUSE to test recovery.
packages/check: ## Verify the locked wheels and Debian archives offline.
build: ## Build PROFILE or the missing images for DEPLOYMENT offline from committed inputs.
packages/tool packages/prepare packages/lock packages/stage packages/apply packages/acquire packages/acquire-debian packages/check build:
	@$(provider_inputs); \
	package_action='$(@F)'; route=none; package_options=(); needs_pool=true; \
	if [[ " $$REPRO_EXPLICIT_INPUTS " == *' STAGE '* && $$package_action != apply ]]; then printf '%s\n' 'STAGE belongs only to packages/apply.' >&2; exit 2; fi; \
	if [[ " $$REPRO_EXPLICIT_INPUTS " == *' UPGRADE_PACKAGE '* && $$package_action != lock && $$package_action != stage ]]; then printf '%s\n' 'UPGRADE_PACKAGE belongs only to packages/lock or packages/stage.' >&2; exit 2; fi; \
	if [[ " $$REPRO_EXPLICIT_INPUTS " == *' DEBIAN_SNAPSHOT '* ]]; then \
		case $$package_action in lock|stage|apply) ;; *) printf '%s\n' 'DEBIAN_SNAPSHOT selects packages/lock, packages/stage or packages/apply.' >&2; exit 2 ;; esac; \
		package_options+=(--debian-snapshot "$$REPRO_DEBIAN_SNAPSHOT"); fi; \
	if [[ $$package_action == build && " $$REPRO_EXPLICIT_INPUTS " == *' DEPLOYMENT '* ]]; then \
		if [[ " $$REPRO_EXPLICIT_INPUTS " == *' PROFILE '* ]]; then printf '%s\n' 'Cannot build DEPLOYMENT with PROFILE. Select one.' >&2; exit 2; fi; \
		[[ -f "$(REPOSITORY_ROOT)/make/deploy.sh" ]] || { printf '%s\n' 'This checkout has no deployment adapter. Build with PROFILE.' >&2; exit 2; }; \
		deployment=$$(choose DEPLOYMENT); \
		exec bash "$(REPOSITORY_ROOT)/make/deploy.sh" build "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$deployment"; \
	fi; \
	declaration=$$($(provider_declaration)); \
	profiles=$$($(provider_query) profiles <<< "$$declaration"); \
	profile=$$(choose PROFILE "$$profiles"); wheel_pool=-; \
	if [[ $$package_action == build ]]; then needs_pool=$$($(provider_query) package-required "$$profile" <<< "$$declaration"); fi; \
	if [[ $$package_action != apply && $$needs_pool == true ]]; then wheel_pool=$$(choose WHEELHOUSE); fi; \
	if [[ $$package_action == acquire && $$NETWORK_INTERFACE_INPUT_ORIGIN != 'command line' && ! -t 0 ]]; then route=none; \
	else case $$package_action in tool|prepare|lock|stage|acquire|acquire-debian) route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN");; esac; fi; \
	if [[ $$package_action == apply && " $$REPRO_EXPLICIT_INPUTS " == *' STAGE '* ]]; then package_options+=(--stage "$$REPRO_STAGE"); fi; \
	if [[ " $$REPRO_EXPLICIT_INPUTS " == *' UPGRADE_PACKAGE '* ]]; then package_options+=(--upgrade-package "$$(choose UPGRADE_PACKAGE)"); fi; \
	if [[ $$package_action == build ]]; then \
		exec bash "$(provider_tools)/image_build.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$profile" "$$wheel_pool"; \
	fi; \
	exec bash "$(provider_tools)/package.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$package_action" "$$wheel_pool" "$$route" --profile "$$profile" "$${package_options[@]}"

.PHONY: test images/acquire images/retire tmp/clean tmp/timer/install cleanup/timer/install
images/acquire: ## Acquire declared images through a named network device into this Docker store.
	@$(provider_inputs); route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN" false); \
	exec bash "$(provider_tools)/acquire.sh" --images "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$route"

test: ## Run TEST_SUITE from compose/test.yml against PROFILE's built image; TEST_WORKERS defaults to 4.
	@$(provider_inputs); profiles=$$($(provider_profiles)); profile=$$(choose PROFILE "$$profiles"); suite=$$(choose TEST_SUITE); \
	exec bash "$(provider_tools)/test.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$profile" "$$suite" "$$REPRO_TEST_PATTERN" "$$REPRO_TEST_WORKERS"

images/retire: ## Remove obsolete owned image IDs after checking active runs, aliases and container borrowers.
	@$(provider_inputs); exec bash "$(provider_tools)/image_retirement.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT"

.PHONY: operations/reconcile
operations/reconcile: ## Close one abandoned RUN wrapper after checking current native clients, input borrowers and dependencies.
	@[[ -n $$REPRO_RECOVERY_RUN ]] || { printf '%s\n' 'Supply RUN=<dated .in-progress directory> on the make command line.' >&2; exit 2; }; \
	$(provider_inputs); exec bash "$(provider_tools)/run_recovery.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$REPRO_RECOVERY_RUN"

ifneq ($(wildcard $(REPOSITORY_ROOT)/make/deploy.sh),)
.PHONY: up down qualify config status logs
up: ## Admit the selected deployment before cooperative retirement and startup.
down: ## Cooperatively retire the selected deployment and preserve its volumes.
qualify: ## Run the same offline deployment admission as up without changing deployed services.
config: ## Render and retain the selected deployment configuration.
status: ## Show and retain the selected deployment's container status.
logs: ## Show and retain the selected deployment's recent logs.
up down qualify config status logs:
	@$(provider_inputs); deployment=$$(choose DEPLOYMENT); \
	exec bash "$(REPOSITORY_ROOT)/make/deploy.sh" '$@' "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$deployment"
endif

tmp/clean: ## Remove expired completed runs, preserving unfinished runs and borrowed inputs.
	@python3 -I -S -B "$(hub_python)/work.py" --root "$(REPOSITORY_ROOT)" clean

tmp/timer/install: ## Install the existing daily cleanup owner for this checkout.
	@python3 -I -S -B "$(hub_python)/work.py" --root "$(REPOSITORY_ROOT)" timer-install

cleanup/timer/install: ## Bind daily image and run cleanup to this checkout and the selected local engine.
	@$(provider_inputs); exec python3 -I -S -B "$(hub_python)/work.py" --root "$(REPOSITORY_ROOT)" timer-install --engine "$$NMR_SELECTED_DOCKER_ENDPOINT"
