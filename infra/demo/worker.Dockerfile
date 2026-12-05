FROM registry.k8s.io/kubectl:v1.36.4@sha256:b8d523e7b8cdc5e3caa0f8891ee9f504abf137dec786e6e0ddd33e4f272c2f13 AS kubectl
FROM docker.io/library/python:3.13.9-alpine@sha256:e5fa639e49b85986c4481e28faa2564b45aa8021413f31026c3856e5911618b1
WORKDIR /app
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
COPY worker-requirements.txt /app/
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes --requirement worker-requirements.txt
COPY --chown=65532:65532 runtime /app/runtime
COPY --chown=65532:65532 demo-worker.py /app/
ARG HARNESS_COMMIT
LABEL org.opencontainers.image.revision.harness=$HARNESS_COMMIT
RUN printf '%s\n' "$HARNESS_COMMIT" > /app/harness-commit
USER 65532:65532
ENTRYPOINT ["python", "-B", "/app/demo-worker.py", "--harness", "/app/runtime"]
