FROM environment

LABEL io.secs-repro.provider.mock-index="1" \
      io.secs-repro.provider.mock-runner="1"

COPY src/secs_inference/__init__.py /opt/secs_inference/__init__.py
COPY src/secs_inference/model_failure.py /opt/secs_inference/model_failure.py
COPY src/secs_inference/provider/ /opt/secs_inference/provider/
RUN python -c 'import pathlib, site; (pathlib.Path(site.getsitepackages()[0]) / "secs-provider.pth").write_text("/opt\n")'
ENV PYTHONDONTWRITEBYTECODE=1 \
    PROVIDER_CORE_IN_CONTAINER=1 \
    PYTHONPATH=/opt \
    PYTHONSAFEPATH=1
RUN python -c 'import provider_core.controller; import secs_inference.provider.main'

RUN useradd --no-create-home --uid 65532 provider \
    && install -d -m 0700 -o 1000 -g 1000 /run/secs/worker \
    && touch /run/secs/worker/.owner-session.lock \
    && chown 1000:1000 /run/secs/worker/.owner-session.lock \
    && chmod 0600 /run/secs/worker/.owner-session.lock
ENV HOME=/tmp \
    PYTHONUNBUFFERED=1
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-m", "secs_inference.provider.main"]
