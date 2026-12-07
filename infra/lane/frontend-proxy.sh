#!/bin/sh
set -eu

# The pinned frontend closes idle sockets after 6 seconds. Retire them from
# Envoy's pool first so Checkout POSTs do not race that close.
template=/home/envoy/envoy.tmpl.yaml
if [ "$(grep -cx '    - name: frontend' "$template")" != 1 ]; then
    echo "Expected one frontend cluster in the bundled Envoy template" >&2
    exit 1
fi

sed '/^    - name: frontend$/a\
      typed_extension_protocol_options:\
        envoy.extensions.upstreams.http.v3.HttpProtocolOptions:\
          "@type": type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions\
          common_http_protocol_options:\
            idle_timeout: 4s\
          explicit_http_config:\
            http_protocol_options: {}
' "$template" > /home/envoy/sre-bench.tmpl.yaml
envsubst < /home/envoy/sre-bench.tmpl.yaml > /home/envoy/envoy.yaml
exec envoy -c /home/envoy/envoy.yaml
