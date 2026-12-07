package main

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"
)

func k656ObserveCatalogCPU(ctx context.Context) {
	// The root of the private cgroup namespace is this container. Do not
	// sample a host or pod counter when that isolation is unavailable.
	cgroup, err := os.ReadFile("/proc/self/cgroup")
	if err != nil || strings.TrimSpace(string(cgroup)) != "0::/" {
		return
	}
	quota, err := os.ReadFile("/sys/fs/cgroup/cpu.max")
	fields := strings.Fields(string(quota))
	if err != nil || len(fields) != 2 {
		return
	}
	limit, err := strconv.ParseUint(fields[0], 10, 64)
	if err != nil && fields[0] != "max" {
		return
	}
	host, err := os.Hostname()
	if err != nil {
		return
	}
	series := fmt.Sprintf("%s/%d", host, time.Now().UnixNano())
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			before := time.Now().UnixMilli()
			stat, err := os.ReadFile("/sys/fs/cgroup/cpu.stat")
			after := time.Now().UnixMilli()
			if err != nil || before > after || before/15000 != after/15000 {
				continue
			}
			counts := make(map[string]uint64, 2)
			for _, line := range strings.Split(string(stat), "\n") {
				key, value, _ := strings.Cut(line, " ")
				if key == "nr_throttled" || key == "nr_periods" {
					if count, err := strconv.ParseUint(value, 10, 64); err == nil {
						counts[key] = count
					}
				}
			}
			throttled, ok := counts["nr_throttled"]
			periods, paired := counts["nr_periods"]
			if ok && paired {
				fmt.Printf("K656_OBS_11 %s %d %d %d %d\n", series, after, limit, throttled, periods)
			} else if ok {
				fmt.Printf("K656_OBS_11 %s %d %d %d\n", series, after, limit, throttled)
			}
		}
	}
}
