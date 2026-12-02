ARG PYTHON_BASE
FROM ${PYTHON_BASE} AS installer
ENV NMR_PROVIDER_TOOLS_IN_CONTAINER=1
COPY tools/bootstrap/acquisition/type_requirements.py /opt/provider-tools/installer/type_requirements.py
COPY tools/bootstrap/acquisition/acquisition_tool/installer/tools/ /opt/provider-tools/installer/tools/
COPY tools/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json /opt/provider-tools/installer/release.json
COPY tools/bootstrap/acquisition/acquisition_tool/installer/wheels/ /opt/provider-tools/installer/wheels/
RUN cd /opt/provider-tools/installer \
    && python -B -m tools.installer --record release.json --pool wheels

FROM scratch AS package_wheels
COPY packages_wheels/ /

FROM scratch AS native_wheels
COPY native_wheels/ /

FROM installer

ARG PACKAGES_VARIANT

LABEL io.secs-repro.packages.variant="${PACKAGES_VARIANT}" \
      io.secs-repro.worker.device-contract="explicit-v1" \
      io.secs-repro.worker.mock-index="1"

COPY requirements/packages-${PACKAGES_VARIANT}.lock /opt/packages/requirements.lock
RUN --mount=type=bind,from=package_wheels,target=/packages_wheels \
    python -m pip install --no-index --require-hashes \
        --no-cache-dir -r /opt/packages/requirements.lock

COPY secs/ /opt/source/secs/
COPY pyproject.toml /opt/source/secs-inference/pyproject.toml
COPY src/ /opt/source/secs-inference/src/

RUN python -m pip install --no-index --no-deps --no-build-isolation \
        /opt/source/secs /opt/source/secs-inference \
    && rm -rf /opt/source \
    && python -m pip check

COPY requirements/native.lock /opt/native-install/requirements.lock
RUN --mount=type=bind,from=native_wheels,target=/native_wheels \
    python -I -m pip install --no-index --require-hashes \
        --no-cache-dir -r /opt/native-install/requirements.lock \
    && python -I -m pip check \
    && rm /opt/native-install/requirements.lock

ENV PROVIDER_CORE_IN_CONTAINER=1

COPY tools/materialize_molformer_cache.py /usr/local/libexec/verify-molformer.py
COPY tools/worker-entrypoint.sh /usr/local/libexec/secs-worker
RUN useradd --no-create-home --uid 65532 secs \
    && install -d -m 0700 -o 1000 -g 1000 /run/secs/worker \
    && touch /run/secs/worker/.owner-session.lock \
    && chown 1000:1000 /run/secs/worker/.owner-session.lock \
    && chmod 0600 /run/secs/worker/.owner-session.lock
ARG PACKAGES_INPUT_ID
LABEL io.secs-repro.packages.input-id="${PACKAGES_INPUT_ID}"
USER 65532:65532
