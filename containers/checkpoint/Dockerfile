FROM python

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONSAFEPATH=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/shared

COPY --from=hub /acquisition_tool/__init__.py /opt/shared/acquisition_tool/__init__.py
COPY --from=hub /acquisition_tool/adapters/ /opt/shared/acquisition_tool/adapters/

COPY --chmod=0555 tools/extract_checkpoint.py /usr/local/libexec/extract_checkpoint.py

USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-P", "/usr/local/libexec/extract_checkpoint.py"]
