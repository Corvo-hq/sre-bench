FROM docker.io/library/busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec AS extract
WORKDIR /udf
COPY histogram-quantile_linux_amd64.tar.gz .
RUN echo '33997073eb6d82b7be4f27f9fc8ec9e28a395e0f20674d5d54bb2fa28a75488d  histogram-quantile_linux_amd64.tar.gz' | sha256sum -c - \
    && tar -xzf histogram-quantile_linux_amd64.tar.gz \
    && chmod 0555 histogram-quantile

FROM docker.io/library/busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec
LABEL sre-bench="true" sre-bench-card="k656"
COPY --from=extract /udf/histogram-quantile /udf/histogramQuantile
COPY --from=extract /udf/LICENSE /udf/LICENSE
