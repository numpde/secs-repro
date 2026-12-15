FROM environment

ARG PACKAGES_VARIANT

LABEL io.secs-repro.packages.variant="${PACKAGES_VARIANT}" \
      io.secs-repro.worker.device-contract="explicit-v1" \
      io.secs-repro.worker.mock-index="1"

COPY --from=upstream / /opt/source/secs/
COPY pyproject.toml /opt/source/secs-inference/pyproject.toml
COPY src/ /opt/source/secs-inference/src/

RUN python -m pip install --no-index --no-deps --no-build-isolation \
        /opt/source/secs /opt/source/secs-inference \
    && rm -rf /opt/source \
    && python -m pip check

ENV PROVIDER_CORE_IN_CONTAINER=1
RUN python -I -B -c 'import secs_inference.provider.worker_model'

COPY tools/materialize_molformer_cache.py /usr/local/libexec/verify-molformer.py
COPY tools/worker-entrypoint.sh /usr/local/libexec/secs-worker
RUN install -d -m 0700 -o 1000 -g 1000 /run/secs/worker \
    && touch /run/secs/worker/.owner-session.lock \
    && chown 1000:1000 /run/secs/worker/.owner-session.lock \
    && chmod 0600 /run/secs/worker/.owner-session.lock
USER 65532:65532
