FROM docker.io/library/golang:1.27.1-bookworm@sha256:648f440f42a0958804efb24df176f806f9d353b41f1c0627f666428e40310f6b AS builder
WORKDIR /src
COPY src/checkout/go.mod src/checkout/go.sum ./
COPY src/checkout/genproto/ ./genproto/
COPY payment_hop.go .
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -o /runtime-svc ./payment_hop.go

FROM gcr.io/distroless/static-debian12:nonroot@sha256:afa5c872c891853ca7fcf1f12c3edb23f7eeef36189728842dd51042ff57f7ab
COPY --from=builder /runtime-svc /runtime-svc
USER 65534
ENTRYPOINT ["/runtime-svc"]
