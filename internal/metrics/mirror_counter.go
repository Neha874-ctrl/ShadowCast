package metrics

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

// DefaultMirrorCountPromQL sums the per-Envoy-instance cumulative upstream request count
// for each cluster while deduplicating by (envoy_cluster_name, instance) and filtering to
// the kubernetes-pods scrape job so duplicate HTTP SD scrapes never double-count requests.
const DefaultMirrorCountPromQL = `sum by (envoy_cluster_name) (max by (envoy_cluster_name, instance) (envoy_cluster_upstream_rq_total{job="kubernetes-pods"}))`

// MirrorStatsFetcher retrieves cumulative requests dispatched by Envoy to each upstream cluster.
// The returned map is keyed by Envoy cluster name (matching xds.ResolvePolicyClusters).
type MirrorStatsFetcher interface {
	FetchClusterMirroredCounts(ctx context.Context) (map[string]int64, error)
}

// PrometheusMirrorFetcher queries Prometheus for envoy_cluster_upstream_rq_total per cluster.
type PrometheusMirrorFetcher struct {
	BaseURL string
	Query   string
	Client  *http.Client
}

// NewPrometheusMirrorFetcher constructs a PrometheusMirrorFetcher with safe defaults.
func NewPrometheusMirrorFetcher(baseURL, query string) *PrometheusMirrorFetcher {
	if strings.TrimSpace(query) == "" {
		query = DefaultMirrorCountPromQL
	}
	return &PrometheusMirrorFetcher{
		BaseURL: strings.TrimRight(strings.TrimSpace(baseURL), "/"),
		Query:   query,
		Client:  &http.Client{Timeout: 5 * time.Second},
	}
}

type promQueryResponse struct {
	Status string `json:"status"`
	Data   struct {
		ResultType string `json:"resultType"`
		Result     []struct {
			Metric map[string]string `json:"metric"`
			Value  []any             `json:"value"`
		} `json:"result"`
	} `json:"data"`
	Error string `json:"error"`
}

func (f *PrometheusMirrorFetcher) FetchClusterMirroredCounts(ctx context.Context) (map[string]int64, error) {
	if f.BaseURL == "" {
		return nil, fmt.Errorf("prometheus base URL is empty")
	}
	q := f.Query
	if q == "" {
		q = DefaultMirrorCountPromQL
	}
	endpoint := f.BaseURL + "/api/v1/query?query=" + url.QueryEscape(q)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to build prometheus query request: %w", err)
	}

	hc := f.Client
	if hc == nil {
		hc = &http.Client{Timeout: 5 * time.Second}
	}
	resp, err := hc.Do(req)
	if err != nil {
		return nil, fmt.Errorf("failed to query prometheus: %w", err)
	}
	defer func() {
		_ = resp.Body.Close()
	}()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("prometheus returned unexpected HTTP status %d", resp.StatusCode)
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, fmt.Errorf("failed to read prometheus response: %w", err)
	}

	var parsed promQueryResponse
	if err := json.Unmarshal(body, &parsed); err != nil {
		return nil, fmt.Errorf("failed to decode prometheus JSON: %w", err)
	}
	if parsed.Status != "success" {
		return nil, fmt.Errorf("prometheus query failed: status=%q error=%q", parsed.Status, parsed.Error)
	}
	if parsed.Data.ResultType != "vector" {
		return nil, fmt.Errorf("prometheus returned unexpected resultType %q", parsed.Data.ResultType)
	}

	counts := make(map[string]int64, len(parsed.Data.Result))
	for _, sample := range parsed.Data.Result {
		clusterName := strings.TrimSpace(sample.Metric["envoy_cluster_name"])
		if clusterName == "" {
			continue
		}
		if len(sample.Value) != 2 {
			return nil, fmt.Errorf("invalid prometheus sample vector length for cluster %q", clusterName)
		}
		rawStr, ok := sample.Value[1].(string)
		if !ok {
			return nil, fmt.Errorf("invalid prometheus sample value type for cluster %q", clusterName)
		}
		val, err := strconv.ParseFloat(rawStr, 64)
		if err != nil || math.IsNaN(val) || math.IsInf(val, 0) || val < 0 {
			return nil, fmt.Errorf("invalid prometheus counter value %q for cluster %q", rawStr, clusterName)
		}
		counts[clusterName] = int64(math.Round(val))
	}
	return counts, nil
}

// EnvoyAdminMirrorFetcher reads cluster.<name>.upstream_rq_total directly from Envoy's /stats.
type EnvoyAdminMirrorFetcher struct {
	AdminURL string
	Client   *http.Client
}

// NewEnvoyAdminMirrorFetcher constructs an EnvoyAdminMirrorFetcher with safe defaults.
func NewEnvoyAdminMirrorFetcher(adminURL string) *EnvoyAdminMirrorFetcher {
	return &EnvoyAdminMirrorFetcher{
		AdminURL: strings.TrimRight(strings.TrimSpace(adminURL), "/"),
		Client:   &http.Client{Timeout: 3 * time.Second},
	}
}

func (f *EnvoyAdminMirrorFetcher) FetchClusterMirroredCounts(ctx context.Context) (map[string]int64, error) {
	if f.AdminURL == "" {
		return nil, fmt.Errorf("envoy admin URL is empty")
	}
	filter := url.QueryEscape(`^cluster\..*\.upstream_rq_total$`)
	endpoint := f.AdminURL + "/stats?filter=" + filter
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to build envoy stats request: %w", err)
	}

	hc := f.Client
	if hc == nil {
		hc = &http.Client{Timeout: 3 * time.Second}
	}
	resp, err := hc.Do(req)
	if err != nil {
		return nil, fmt.Errorf("failed to fetch envoy stats: %w", err)
	}
	defer func() {
		_ = resp.Body.Close()
	}()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("envoy stats returned unexpected HTTP status %d", resp.StatusCode)
	}

	return ParseEnvoyStats(io.LimitReader(resp.Body, 4<<20))
}

// ParseEnvoyStats extracts cluster.<name>.upstream_rq_total counters from Envoy's text /stats output.
func ParseEnvoyStats(r io.Reader) (map[string]int64, error) {
	counts := make(map[string]int64)
	scanner := bufio.NewScanner(r)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if !strings.HasPrefix(line, "cluster.") {
			continue
		}
		sep := strings.Index(line, ":")
		if sep <= 0 {
			continue
		}
		statName := strings.TrimSpace(line[:sep])
		if !strings.HasSuffix(statName, ".upstream_rq_total") {
			continue
		}
		clusterName := strings.TrimPrefix(statName, "cluster.")
		clusterName = strings.TrimSuffix(clusterName, ".upstream_rq_total")
		if clusterName == "" {
			continue
		}
		valStr := strings.TrimSpace(line[sep+1:])
		val, err := strconv.ParseInt(valStr, 10, 64)
		if err != nil || val < 0 {
			return nil, fmt.Errorf("invalid envoy counter value %q for cluster %q", valStr, clusterName)
		}
		counts[clusterName] = val
	}
	if err := scanner.Err(); err != nil {
		return nil, fmt.Errorf("failed to scan envoy stats: %w", err)
	}
	return counts, nil
}

type policyCounterState struct {
	clusterName string
	lastRaw     int64
	baseOffset  int64
	total       int64
}

// MirrorCountTracker maintains monotonic per-ShadowPolicy mirrored-request totals across
// Envoy restarts and target-service updates, keyed by policy UID so deleting and recreating
// a policy with the same name starts from a clean counter.
type MirrorCountTracker struct {
	mu     sync.Mutex
	states map[string]*policyCounterState
}

// NewMirrorCountTracker creates an empty MirrorCountTracker.
func NewMirrorCountTracker() *MirrorCountTracker {
	return &MirrorCountTracker{
		states: make(map[string]*policyCounterState),
	}
}

// Observe records a new raw cumulative upstream request count for policyUID/clusterName
// and returns the monotonic total to persist in status.totalRequestsMirrored.
func (t *MirrorCountTracker) Observe(policyUID, clusterName string, rawCount, persistedTotal int64) int64 {
	if rawCount < 0 {
		rawCount = 0
	}
	t.mu.Lock()
	defer t.mu.Unlock()

	st, exists := t.states[policyUID]
	if !exists {
		st = &policyCounterState{
			clusterName: clusterName,
			lastRaw:     rawCount,
		}
		if rawCount >= persistedTotal {
			st.baseOffset = 0
			st.total = rawCount
		} else {
			// Envoy restarted before the controller observed the previous counter epoch.
			st.baseOffset = persistedTotal
			st.total = persistedTotal + rawCount
		}
		t.states[policyUID] = st
		return st.total
	}

	if st.clusterName != clusterName {
		// Policy target cluster changed: preserve prior mirrored count and begin tracking new cluster.
		if persistedTotal > st.total {
			st.total = persistedTotal
		}
		st.clusterName = clusterName
		st.baseOffset = st.total
		st.lastRaw = rawCount
		st.total = st.baseOffset + rawCount
		return st.total
	}

	if rawCount < st.lastRaw {
		// Envoy counter reset (pod/process restart): roll previous total into baseOffset.
		st.baseOffset = st.total
	}
	st.lastRaw = rawCount
	candidate := st.baseOffset + rawCount
	if candidate < persistedTotal {
		st.baseOffset = persistedTotal - rawCount
		candidate = persistedTotal
	}
	st.total = candidate
	return st.total
}

// Prune removes state for deleted policy UIDs so memory stays bounded.
func (t *MirrorCountTracker) Prune(activeUIDs map[string]struct{}) {
	t.mu.Lock()
	defer t.mu.Unlock()
	for uid := range t.states {
		if _, ok := activeUIDs[uid]; !ok {
			delete(t.states, uid)
		}
	}
}
