FROM docker.io/fullstorydev/grpcurl:v1.9.3@sha256:085e183ca334eb4e81ca81ee12cbb2b2737505d1d77f5e33dabc5d066593d998 AS grpcurl
FROM docker.io/library/python:3.13.9-alpine@sha256:e5fa639e49b85986c4481e28faa2564b45aa8021413f31026c3856e5911618b1
WORKDIR /app
COPY --from=grpcurl /bin/grpcurl /usr/local/bin/grpcurl
ADD --chmod=0444 --checksum=sha256:28e2c4badedcbed88543afdafc8c60f9d9e9e5cc499ee3b7098a6438d3deaf85 https://raw.githubusercontent.com/open-telemetry/opentelemetry-demo/3.1.0/pb/demo.proto /app/demo.proto
COPY requirements.txt /app/
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes --requirement requirements.txt
COPY server.py bridge.py public_results.py services.json index.html app.js style.css /app/
USER 65532:65532
ENTRYPOINT ["python", "-B", "/app/server.py"]
