# The clankerswarm e2e image (record §10.7): a vanilla Debian with the pinned git, uv (and the
# Python it installs), the claude CLI and herdr, as user tester (uid 1000). Built by
# tests/e2e/harness/container.py, which passes versions.env as build arguments and puts this
# checkout's pyproject.toml and uv.lock in the context as cs-py/: their packages are fetched once
# here, so a container syncs the checkout offline (`uv sync --frozen --offline`).
ARG NODE_VERSION
FROM node:${NODE_VERSION}-trixie-slim

ARG UV_VERSION
ARG PYTHON_VERSION
ARG CLAUDE_VERSION
ARG HERDR_VERSION
ARG HERDR_SHA256_X86_64
ARG HERDR_SHA256_AARCH64
ARG GIT_VERSION

# python3: Debian's, for the entrypoint only (the checkout runs on uv's pinned Python)
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends git python3 curl ca-certificates procps; \
    rm -rf /var/lib/apt/lists/*; \
    got=$(git --version); \
    [ "$got" = "git version ${GIT_VERSION}" ] || { echo "$got, expected ${GIT_VERSION}" >&2; exit 1; }

# uv and herdr: pinned release binaries for this architecture, checked against their sha256
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) triple=x86_64-unknown-linux-gnu; herdr=x86_64; sum="$HERDR_SHA256_X86_64" ;; \
      arm64) triple=aarch64-unknown-linux-gnu; herdr=aarch64; sum="$HERDR_SHA256_AARCH64" ;; \
      *) echo "unsupported architecture: $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    tmp=$(mktemp -d); cd "$tmp"; \
    uv=uv-$triple.tar.gz; \
    curl -fsSLO "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/$uv"; \
    curl -fsSLO "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/$uv.sha256"; \
    sha256sum -c "$uv.sha256"; \
    tar xzf "$uv"; install -m 0755 "uv-$triple/uv" "uv-$triple/uvx" /usr/local/bin/; \
    curl -fsSLo herdr "https://github.com/herdrdev/herdr/releases/download/v${HERDR_VERSION}/herdr-linux-$herdr"; \
    echo "$sum  herdr" | sha256sum -c -; \
    install -m 0755 herdr /usr/local/bin/herdr; \
    cd /; rm -rf "$tmp"

ENV DISABLE_AUTOUPDATER=1
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_VERSION}" && npm cache clean --force

# The base image's user `node` holds uid 1000; tester takes it
RUN userdel -r node \
 && useradd -m -u 1000 -U -d /home/tester -s /bin/bash tester \
 && install -d -o tester -g tester /work /v2 /srv /opt/uv-python /opt/uv-cache /opt/cs-py

# The checkout's Python and packages, resolved once so a container's sync runs offline: the
# project's own build (uv_build) included, through a stub package; the stdlib byte-compiled
# here, so no first import in a container writes under /opt/uv-python (the footprint check)
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_CACHE_DIR=/opt/uv-cache UV_PYTHON=${PYTHON_VERSION} \
    UV_LINK_MODE=copy
COPY --chown=tester:tester cs-py/pyproject.toml cs-py/uv.lock /opt/cs-py/
USER tester
RUN set -eu; uv python install "${PYTHON_VERSION}"; \
    "$(uv python find "${PYTHON_VERSION}")" -m compileall -q -j0 -x '/(test|tests|idle_test)/' \
      /opt/uv-python; \
    mkdir -p /opt/cs-py/src/clankerswarm; touch /opt/cs-py/src/clankerswarm/__init__.py; \
    uv sync --frozen --project /opt/cs-py; \
    rm -rf /opt/cs-py/.venv /opt/cs-py/src
USER root

# /v2/.venv (the container's sync of the checkout) first on PATH, in login shells too
ENV UV_OFFLINE=1 PATH=/v2/.venv/bin:$PATH
RUN echo 'export PATH=/v2/.venv/bin:$PATH' > /etc/profile.d/clankerswarm.sh
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh
USER tester
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["bash"]
