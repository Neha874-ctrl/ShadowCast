package metrics

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestPrometheusMirrorFetcher_ParsesValidVectorAndRejectsErrors(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Header.Get("X-Mode") {
		case "http-err":
			w.WriteHeader(http.StatusServiceUnavailable)
		case "bad-json":
			_, _ = w.Write([]byte(`{not-json`))
		case "prom-err":
			_, _ = w.Write([]byte(`{"status":"error","error":"bad query"}`))
		case "nan":
			_, _ = w.Write([]byte(`{"status":"success","data":{"resultType":"vector","result":[{"metric":{"envoy_cluster_name":"shadow-a"},"value":[1,"NaN"]}]}}`))
		case "matrix":
			_, _ = w.Write([]byte(`{"status":"success","data":{"resultType":"matrix","result":[]}}`))
		default:
			_, _ = w.Write([]byte(`{
				"status": "success",
				"data": {
					"resultType": "vector",
					"result": [
						{"metric": {"envoy_cluster_name": "shadow-a"}, "value": [1700000000, "42"]},
						{"metric": {"envoy_cluster_name": "shadow-b"}, "value": [1700000000, "7"]}
					]
				}
			}`))
		}
	}))
	defer srv.Close()

	fetcher := NewPrometheusMirrorFetcher(srv.URL, "")
	counts, err := fetcher.FetchClusterMirroredCounts(context.Background())
	if err != nil {
		t.Fatalf("expected valid parse, got %v", err)
	}
	if counts["shadow-a"] != 42 || counts["shadow-b"] != 7 {
		t.Fatalf("unexpected counts: %+v", counts)
	}

	for _, mode := range []string{"http-err", "bad-json", "prom-err", "nan", "matrix"} {
		t.Run(mode, func(t *testing.T) {
			f := NewPrometheusMirrorFetcher(srv.URL, "")
			f.Client = &http.Client{Transport: headerRoundTripper{base: http.DefaultTransport, mode: mode}}
			if _, err := f.FetchClusterMirroredCounts(context.Background()); err == nil {
				t.Errorf("expected error for mode %q, got nil", mode)
			}
		})
	}
}

type headerRoundTripper struct {
	base http.RoundTripper
	mode string
}

func (h headerRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	clone := req.Clone(req.Context())
	clone.Header.Set("X-Mode", h.mode)
	return h.base.RoundTrip(clone)
}

func TestEnvoyAdminMirrorFetcher_ParsesStats(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(strings.Join([]string{
			"cluster.order-service.upstream_rq_total: 100",
			"cluster.diferencia-service.upstream_rq_total: 25",
			"cluster.shadow-b.upstream_rq_total: 9",
			"cluster.order-service.retry_or_shadow_abandoned: 1",
		}, "\n")))
	}))
	defer srv.Close()

	fetcher := NewEnvoyAdminMirrorFetcher(srv.URL)
	counts, err := fetcher.FetchClusterMirroredCounts(context.Background())
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if counts["order-service"] != 100 || counts["diferencia-service"] != 25 || counts["shadow-b"] != 9 {
		t.Fatalf("unexpected parsed counts: %+v", counts)
	}
	if len(counts) != 3 {
		t.Fatalf("expected exactly 3 upstream_rq_total entries, got %d", len(counts))
	}

	if _, err := ParseEnvoyStats(strings.NewReader("cluster.bad.upstream_rq_total: -5\n")); err == nil {
		t.Errorf("expected error on negative Envoy counter")
	}
}

func TestMirrorCountTracker_HandlesResetsTargetChangeAndRecreate(t *testing.T) {
	tr := NewMirrorCountTracker()

	// Normal monotonic progression
	if got := tr.Observe("uid-1", "shadow-a", 10, 0); got != 10 {
		t.Fatalf("got %d, want 10", got)
	}
	if got := tr.Observe("uid-1", "shadow-a", 25, 10); got != 25 {
		t.Fatalf("got %d, want 25", got)
	}

	// Envoy restart resets raw counter from 25 -> 4: total must be 25 + 4 = 29
	if got := tr.Observe("uid-1", "shadow-a", 4, 25); got != 29 {
		t.Fatalf("after Envoy reset got %d, want 29", got)
	}
	if got := tr.Observe("uid-1", "shadow-a", 10, 29); got != 35 {
		t.Fatalf("after recovery increment got %d, want 35", got)
	}

	// Target cluster change preserves prior 35 and adds new cluster count
	if got := tr.Observe("uid-1", "shadow-a-v2", 6, 35); got != 41 {
		t.Fatalf("after target change got %d, want 41", got)
	}

	// Recreated policy (new UID) starts from its own epoch
	if got := tr.Observe("uid-2", "shadow-a", 3, 0); got != 3 {
		t.Fatalf("for recreated UID got %d, want 3", got)
	}

	// Controller restart when Envoy also restarted (raw < persistedTotal)
	trRestart := NewMirrorCountTracker()
	if got := trRestart.Observe("uid-3", "shadow-c", 5, 100); got != 105 {
		t.Fatalf("after controller+envoy restart got %d, want 105", got)
	}

	// Prune removes deleted UID
	tr.Prune(map[string]struct{}{"uid-2": {}})
	tr.mu.Lock()
	_, stillHasUID1 := tr.states["uid-1"]
	_, stillHasUID2 := tr.states["uid-2"]
	tr.mu.Unlock()
	if stillHasUID1 || !stillHasUID2 {
		t.Fatalf("expected uid-1 pruned and uid-2 retained")
	}
}
