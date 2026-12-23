FROM python:3.15-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017 AS build
WORKDIR /build
COPY requirements.lock ./
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml ./
COPY dirigentenstab ./dirigentenstab
# Build with the locked setuptools (no unpinned isolated build environment); the runtime does not need it.
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps --no-build-isolation . \
    && /opt/venv/bin/pip uninstall -y setuptools

FROM python:3.15-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017
LABEL org.opencontainers.image.source="https://github.com/candlelightner/dirigentenstab" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.description="CloudStack-backed hierarchical AI agent manager"
RUN useradd --uid 10001 --create-home dirigent && mkdir /data && chown 10001:10001 /data
COPY --from=build /opt/venv /opt/venv
COPY LICENSE docs/THIRD_PARTY.md /usr/share/doc/dirigentenstab/
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
WORKDIR /home/dirigent
EXPOSE 8088
CMD ["dirigentenstab"]
