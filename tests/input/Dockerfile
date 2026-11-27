ARG PACKAGES_IMAGE
FROM ${PACKAGES_IMAGE}
USER 0:0
COPY requirements/provider.lock /tmp/provider-test.lock
RUN --mount=type=bind,source=provider_wheels,target=/provider_wheels \
    python -m pip install --no-index --require-hashes --no-cache-dir -r /tmp/provider-test.lock \
    && python -m pip check \
    && rm /tmp/provider-test.lock
USER 65532:65532
