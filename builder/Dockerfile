FROM docker:cli
RUN apk add --no-cache python3
WORKDIR /opt/builder
COPY --chmod=0644 Dockerfile verify.sh .dockerignore ./
COPY --chmod=0644 ci/common.py ci/local.py ./ci/
ARG SOURCE_REVISION
RUN chmod 0755 ci && printf '%s\n' "$SOURCE_REVISION" > revision \
    && python3 -c 'import re; assert re.fullmatch("[0-9a-f]{40}\n", open("revision").read())'
LABEL org.opencontainers.image.source="https://github.com/jbeckman1974/lostsurveyor-wordpress" \
      org.opencontainers.image.revision="$SOURCE_REVISION" \
      org.opencontainers.image.description="One-shot AMD64 WordPress and libvips builder"
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
ENTRYPOINT ["python3", "/opt/builder/ci/local.py"]
CMD ["check"]
