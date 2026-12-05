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
			for _, line := range strings.Split(string(stat), "\n") {
				key, value, _ := strings.Cut(line, " ")
				if key == "nr_throttled" {
					if count, err := strconv.ParseUint(value, 10, 64); err == nil {
						fmt.Printf("CATALOG_CGROUP_CPU %s %d %d %d\n", series, after, limit, count)
					}
					break
				}
			}
		}
	}
}
