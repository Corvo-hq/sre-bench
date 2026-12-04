package main

import (
	"context"
	"fmt"
	"os"
	"time"

	"go.opentelemetry.io/otel/trace"
)

var k656ShippingSlots = make(chan struct{}, 2)

func k656ShippingSlot(ctx context.Context) (func(), error) {
	traceID := trace.SpanContextFromContext(ctx).TraceID().String()
	if traceID[:8] != "6546560a" && traceID[:8] != "6546560b" {
		return func() {}, nil
	}
	started := time.Now()
	select {
	case k656ShippingSlots <- struct{}{}:
		if time.Since(started) >= 120*time.Millisecond {
			fmt.Fprintf(os.Stderr, "CHECKOUT_SHIPPING_POOL_WAIT %s %d\n", traceID, time.Now().Unix())
		}
		return func() { <-k656ShippingSlots }, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}
