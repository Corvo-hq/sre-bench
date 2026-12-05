package main

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"

	"github.com/IBM/sarama"
	"go.opentelemetry.io/otel/trace"
)

var k656ShippingSlots = make(chan struct{}, 4)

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

type k656KafkaLane struct {
	slot     chan struct{}
	producer sarama.SyncProducer
	config   *sarama.Config
}

var k656KafkaLanes = [2]k656KafkaLane{
	{slot: make(chan struct{}, 1)},
	{slot: make(chan struct{}, 1)},
}

func (lane *k656KafkaLane) throttles() int64 {
	var count int64
	lane.config.MetricRegistry.Each(func(name string, value interface{}) {
		if strings.HasPrefix(name, "throttle-time-in-ms-for-broker-") {
			if histogram, ok := value.(interface{ Count() int64 }); ok {
				count += histogram.Count()
			}
		}
	})
	return count
}

func k656SynchronousOrder(ctx context.Context, broker, topic string, message *sarama.ProducerMessage) error {
	traceID := trace.SpanContextFromContext(ctx).TraceID().String()
	partition := 0
	if strings.HasPrefix(traceID, "6546560b") {
		partition = 1
	}
	lane := &k656KafkaLanes[partition]
	queued := time.Now()
	select {
	case lane.slot <- struct{}{}:
	case <-ctx.Done():
		return ctx.Err()
	}
	defer func() { <-lane.slot }()
	if duration := time.Since(queued); duration >= 120*time.Millisecond {
		fmt.Fprintf(os.Stderr, "CHECKOUT_KAFKA_QUEUE %s %d\n", traceID, time.Now().Unix())
	}
	if lane.producer == nil {
		cfg := sarama.NewConfig()
		run := strings.TrimPrefix(topic, "k656-pilot-k30-")
		cfg.ClientID = fmt.Sprintf("k656-%s-%c", run, 'a'+partition)
		cfg.Version = sarama.V3_6_0_0
		cfg.Producer.Return.Successes = true
		cfg.Producer.RequiredAcks = sarama.WaitForAll
		cfg.Producer.Partitioner = sarama.NewManualPartitioner
		cfg.Producer.Retry.Max = 0
		cfg.Producer.Timeout = 3 * time.Second
		cfg.Net.ReadTimeout = 4 * time.Second
		cfg.Net.WriteTimeout = 4 * time.Second
		cfg.Net.DialTimeout = 2 * time.Second
		var err error
		lane.producer, err = sarama.NewSyncProducer([]string{broker}, cfg)
		if err != nil {
			return err
		}
		lane.config = cfg
	}
	message.Partition = int32(partition)
	before := lane.throttles()
	_, _, err := lane.producer.SendMessage(message)
	if lane.throttles() > before {
		fmt.Fprintf(os.Stderr, "KAFKA_PRODUCER_THROTTLE %s %d\n", traceID, time.Now().Unix())
	}
	return err
}
