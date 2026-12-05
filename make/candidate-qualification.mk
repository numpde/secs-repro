.PHONY: candidates/qualification
candidates/qualification: private export ARCHIVE_INPUT := $(if $(filter command line,$(origin ARCHIVE)),$(value ARCHIVE),)
candidates/qualification: private export QUALIFICATION_GPU_INPUT := $(value CANDIDATE_GPU)
candidates/qualification: private export QUALIFICATION_CPUS_INPUT := $(value CANDIDATE_CPUS)
candidates/qualification: private export QUALIFICATION_MEMORY_INPUT := $(value CANDIDATE_MEMORY)
candidates/qualification: private export QUALIFICATION_DTYPE_INPUT := $(if $(value CANDIDATE_DTYPE),$(value CANDIDATE_DTYPE),bfloat16)
candidates/qualification:
	@$(provider_inputs); exec bash make/candidate-qualification.sh "$$NMR_SELECTED_DOCKER_ENDPOINT" "$(CHECKPOINT_DIRECTORY)"
