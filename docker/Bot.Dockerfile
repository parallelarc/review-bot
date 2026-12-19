FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS base
FROM base AS cli
COPY docker/install_codex.py /tmp/
RUN --mount=type=cache,id=review-bot-cli,target=/var/cache/review-cli python /tmp/install_codex.py && \
    /usr/local/lib/codex/bin/codex --version && \
    /usr/local/lib/codex/codex-path/rg --version && \
    test -x /usr/local/lib/codex/bin/codex-code-mode-host && \
    test -x /usr/local/lib/codex/codex-resources/bwrap

FROM base AS skill
COPY docker/install_skill.py src/review_bot/review/codex.py /tmp/
RUN python /tmp/install_skill.py

FROM base AS git
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && apt-get update && apt-get install -y --no-install-recommends git && rm -r /var/lib/apt/lists/*
WORKDIR /app

FROM git AS prepare
RUN pip install --disable-pip-version-check --no-cache-dir 'packaging>=24'
COPY --chmod=0444 docker/prepare.py ./
ENTRYPOINT ["python", "-B", "/app/prepare.py"]

FROM git AS dependencies
COPY --chmod=0444 requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt

FROM dependencies AS tests
COPY src/review_bot/ ./review_bot/
COPY tests/test_*.py ./tests/
COPY examples/projects.toml examples/github.toml ./examples/
COPY bot ./
RUN chmod -R a=rX ./bot ./review_bot ./tests ./examples
USER 65534:65534
CMD ["python", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]

FROM dependencies AS runtime
COPY --from=cli /usr/local/lib/codex /usr/local/lib/codex
ENV PATH="/usr/local/lib/codex/bin:/usr/local/lib/codex/codex-path:${PATH}"

FROM base AS engine
ARG TARGETARCH
RUN case "$TARGETARCH" in \
      amd64) sum=23585389cd1f92d7b2a61e0127a93c11011261aadf7fdf83e28a7817bd89e0aa ;; \
      arm64) sum=50c7e64dec8530341f9137613e4b8127c5269f3d45219dcf1a197cd8ef5b8512 ;; \
      *) exit 1 ;; esac && \
    python -c "import urllib.request; urllib.request.urlretrieve('https://download.docker.com/linux/debian/dists/bookworm/pool/stable/${TARGETARCH}/docker-ce-cli_29.9.3-1~debian.12~bookworm_${TARGETARCH}.deb','/tmp/cli.deb')" && \
    echo "$sum  /tmp/cli.deb" | sha256sum -c - && dpkg-deb -x /tmp/cli.deb /out

FROM runtime AS bot
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/review USER=review
# Enforce traversal permissions on the image, independent of host UID mapping.
RUN install -d -m 0710 -g 65531 "$HOME"
COPY --from=skill /usr/local/share/review-bot/ /usr/local/share/review-bot/
COPY --from=engine /out/usr/bin/docker /usr/local/bin/
COPY --chmod=0555 docker/Deps.Dockerfile docker/Agent.Dockerfile ./docker/
COPY src/review_bot/ ./review_bot/
RUN chmod -R a=rX ./review_bot
ENTRYPOINT ["python", "-m", "review_bot"]
