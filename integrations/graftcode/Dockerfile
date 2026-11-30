# Linux arm64 only. Stage the exact inputs described in Docs/GRAFTCODE.md.
FROM docker.io/library/python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CHECKPOINT_DISABLE=1 \
    OASIS_REMOTE_STATE_DIR=/var/lib/oasis-worker \
    OASIS_REMOTE_RUNTIME_DIR=/run/oasis-worker \
    OASIS_REMOTE_TOKEN_FILE=/run/secrets/oasis-worker-token

RUN test "$(dpkg --print-architecture)" = arm64 \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git libatomic1 procps \
 && rm -rf /var/lib/apt/lists/* \
 && /bin/ps --version \
 && /bin/ps -axo pid=,pgid=,stat= >/dev/null

COPY requirements.txt gg_linux_arm64.tar.gz terraform_1.15.7_linux_arm64.zip oasis_tfmutate-*.whl /tmp/oasis-build/
RUN cd /tmp/oasis-build \
 && printf '%s  %s\n' \
       '79dc048ea77287d604f2309cecb796ed75cdcd5eaf6424fd9122b5dddf2a679e' 'gg_linux_arm64.tar.gz' \
       '7a9e92105ede978cf9049a2fbe53dfe67c6a8da4b4d7f613d89e7dd7c63ec40d' 'terraform_1.15.7_linux_arm64.zip' | sha256sum -c - \
 && install -d /opt/graftcode \
 && tar -xzf gg_linux_arm64.tar.gz -C /opt/graftcode bin/gg \
 && python -c 'import zipfile; zipfile.ZipFile("terraform_1.15.7_linux_arm64.zip").extract("terraform", "/usr/local/bin")' \
 && chmod 0755 /usr/local/bin/terraform /opt/graftcode/bin/gg \
 && python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt \
 && python -m pip install --no-index --no-deps oasis_tfmutate-*.whl \
 && python -m pip check \
 && CHECKPOINT_DISABLE=1 terraform version \
 && /opt/graftcode/bin/gg --help >/dev/null \
 && rm -rf /tmp/oasis-build

COPY launch.py /opt/oasis-worker/launch.py
COPY receiver/ /opt/oasis-worker/receiver/
RUN install -d -m 0700 -o 10000 -g 10000 /var/lib/oasis-worker /run/oasis-worker
USER 10000:10000
EXPOSE 16411
HEALTHCHECK --interval=30s --timeout=12s --start-period=45s --retries=3 \
    CMD ["/usr/local/bin/python", "/opt/oasis-worker/launch.py", "--healthcheck"]
ENTRYPOINT ["/usr/local/bin/python", "/opt/oasis-worker/launch.py"]
