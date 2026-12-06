package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"os"
	"strings"
	"time"

	pb "github.com/open-telemetry/opentelemetry-demo/src/checkout/genproto/oteldemo"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
)

type paymentHop struct {
	pb.UnimplementedPaymentServiceServer
	upstream pb.PaymentServiceClient
}

func selectedDelay(traceID string) time.Duration {
	if len(traceID) != 32 {
		return 0
	}
	tenant := map[string]string{"6546560a": "tenant-a", "6546560b": "tenant-b"}[traceID[:8]]
	if tenant == "" {
		return 0
	}
	raw, err := os.ReadFile("/runtime/profile.json")
	if err != nil {
		return 0
	}
	var cfg struct {
		Profile   string `json:"profile"`
		Condition string `json:"condition"`
		Intensity int    `json:"intensity"`
	}
	if json.Unmarshal(raw, &cfg) != nil || (cfg.Profile != "payment-hop-tail" && cfg.Profile != "p1-2fdd35a78f08125d") || cfg.Condition != tenant {
		return 0
	}
	switch cfg.Intensity {
	case 150, 300, 500, 700:
		return time.Duration(cfg.Intensity) * time.Millisecond
	default:
		return 0
	}
}

func (p paymentHop) Charge(ctx context.Context, req *pb.ChargeRequest) (*pb.ChargeResponse, error) {
	incoming, _ := metadata.FromIncomingContext(ctx)
	outgoing := metadata.MD{}
	var traceID string
	for _, key := range []string{"traceparent", "tracestate"} {
		if values := incoming.Get(key); len(values) == 1 {
			outgoing.Set(key, values[0])
			if key == "traceparent" {
				parts := strings.Split(values[0], "-")
				if len(parts) == 4 {
					traceID = parts[1]
				}
			}
		}
	}
	ctx = metadata.NewOutgoingContext(ctx, outgoing)
	started := time.Now()
	response, err := p.upstream.Charge(ctx, req)
	upstream := time.Since(started)
	if delay := selectedDelay(traceID); err == nil && delay > 0 {
		timer := time.NewTimer(delay)
		defer timer.Stop()
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-timer.C:
			fmt.Printf("K656_OBS_10 %d %d %d\n",
				time.Now().Unix(), upstream.Milliseconds(), time.Since(started).Milliseconds())
		}
	}
	return response, err
}

func main() {
	conn, err := grpc.NewClient("sre-bench-svc-d-origin:8080",
		grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		log.Fatal(err)
	}
	defer conn.Close()
	listener, err := net.Listen("tcp", ":8080")
	if err != nil {
		log.Fatal(err)
	}
	server := grpc.NewServer(grpc.MaxRecvMsgSize(64 * 1024), grpc.MaxConcurrentStreams(32))
	pb.RegisterPaymentServiceServer(server, paymentHop{upstream: pb.NewPaymentServiceClient(conn)})
	if err := server.Serve(listener); err != nil {
		log.Fatal(err)
	}
}
