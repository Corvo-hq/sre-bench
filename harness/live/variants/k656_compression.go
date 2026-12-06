package main

import (
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math/rand/v2"
	"os"
	"sync"
	"sync/atomic"
	"time"

	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/status"
)

const k656CatalogWorkers = 2

var k656Compressing atomic.Int32
var k656CatalogSlots = make(chan struct{}, k656CatalogWorkers)

func k656CompressionCycle(ctx context.Context) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	var currentRun string
	var next time.Time
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			raw, err := os.ReadFile("/sre-bench/profile.json")
			var cfg struct {
				RunID     string `json:"run_id"`
				Profile   string `json:"profile"`
				Condition string `json:"condition"`
				Intensity int    `json:"intensity"`
			}
			if err != nil || json.Unmarshal(raw, &cfg) != nil || cfg.RunID == "" ||
				(cfg.Profile != "catalog-compression-cycle" && cfg.Profile != "p1-3ff5ddf07539ecef") ||
				(cfg.Condition != "browse-peak" && cfg.Condition != "checkout-peak") ||
				(cfg.Intensity != 10 && cfg.Intensity != 20 && cfg.Intensity != 40) {
				currentRun = ""
				continue
			}
			if currentRun != cfg.RunID || !now.Before(next) {
				currentRun = cfg.RunID
				next = now.Add(time.Duration(cfg.Intensity) * time.Second)
				k656Compress(ctx, now.Add(3*time.Second))
			}
		}
	}
}

func k656Compress(ctx context.Context, deadline time.Time) {
	var workers sync.WaitGroup
	for index := range k656CatalogWorkers {
		workers.Add(1)
		go func() {
			defer workers.Done()
			select {
			case <-ctx.Done():
				return
			case k656CatalogSlots <- struct{}{}:
			}
			defer func() { <-k656CatalogSlots }()
			k656Compressing.Add(1)
			defer k656Compressing.Add(-1)
			input := make([]byte, 128*1024)
			source := rand.NewChaCha8([32]byte{byte(index)})
			_, _ = source.Read(input)
			compressor, err := gzip.NewWriterLevel(io.Discard, gzip.BestCompression)
			if err != nil {
				return
			}
			for ctx.Err() == nil && time.Now().Before(deadline) {
				compressor.Reset(io.Discard)
				_, err := compressor.Write(input)
				closeErr := compressor.Close()
				if err != nil || closeErr != nil {
					return
				}
			}
		}()
	}
	workers.Wait()
}

func k656CatalogLatency(ctx context.Context, request any, info *grpc.UnaryServerInfo,
	handler grpc.UnaryHandler) (any, error) {
	started := time.Now()
	competing := k656Compressing.Load() > 0
	select {
	case <-ctx.Done():
		return nil, status.FromContextError(ctx.Err()).Err()
	case k656CatalogSlots <- struct{}{}:
	}
	defer func() { <-k656CatalogSlots }()

	result, err := handler(ctx, request)
	traceID := trace.SpanContextFromContext(ctx).TraceID().String()
	if competing && (traceID[:8] == "6546560a" || traceID[:8] == "6546560b") &&
		time.Since(started) >= 25*time.Millisecond {
		fmt.Fprintf(os.Stderr, "K656_OBS_06 %s %d\n", traceID, time.Now().Unix())
	}
	return result, err
}
