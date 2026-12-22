FROM python:3.12-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70 AS build
WORKDIR /build
COPY requirements.lock ./
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml ./
COPY dirigentenstab ./dirigentenstab
# Build with the locked setuptools (no unpinned isolated build environment); the runtime does not need it.
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps --no-build-isolation . \
    && /opt/venv/bin/pip uninstall -y setuptools

FROM python:3.12-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70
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
