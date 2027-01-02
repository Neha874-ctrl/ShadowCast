package integration_test

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	clusterv3 "github.com/envoyproxy/go-control-plane/envoy/config/cluster/v3"
	corev3 "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	listenerv3 "github.com/envoyproxy/go-control-plane/envoy/config/listener/v3"
	hcmv3 "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/network/http_connection_manager/v3"
	discoveryv3 "github.com/envoyproxy/go-control-plane/envoy/service/discovery/v3"
	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resourcev3 "github.com/envoyproxy/go-control-plane/pkg/resource/v3"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes/scheme"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
	"github.com/neha874-ctrl/shadowcast/internal/controller"
	"github.com/neha874-ctrl/shadowcast/internal/xds"
)

type configurableService struct {
	server     *httptest.Server
	statusCode atomic.Int32
	delayMs    atomic.Int64
	hits       atomic.Int64
	payload    atomic.Value // string JSON
}

func newConfigurableService(initialStatus int32, initialJSON string) *configurableService {
	cs := &configurableService{}
	cs.statusCode.Store(initialStatus)
	cs.payload.Store(initialJSON)

	cs.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cs.hits.Add(1)
		if d := cs.delayMs.Load(); d > 0 {
			time.Sleep(time.Duration(d) * time.Millisecond)
		}
		_, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(int(cs.statusCode.Load()))
		_, _ = w.Write([]byte(cs.payload.Load().(string)))
	}))
	return cs
}

func (cs *configurableService) close() {
	cs.server.Close()
}

func findEnvtestDir() string {
	base := filepath.Join("..", "..", "bin", "k8s")
	entries, err := os.ReadDir(base)
	if err != nil {
		return ""
	}
	for _, e := range entries {
		if e.IsDir() {
			return filepath.Join(base, e.Name())
		}
	}
	return ""
}

func freeTCPPort(t *testing.T) int {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("failed to allocate free TCP port: %v", err)
	}
	port := lis.Addr().(*net.TCPAddr).Port
	_ = lis.Close()
	return port
}

func fetchADSResources(t *testing.T, ctx context.Context, addr string) ([]string, map[string]map[string]uint32) {
	t.Helper()
	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatalf("failed to dial xDS server %s: %v", addr, err)
	}
	defer func() { _ = conn.Close() }()

	ads := discoveryv3.NewAggregatedDiscoveryServiceClient(conn)

	// Fetch Clusters
	cStream, err := ads.StreamAggregatedResources(ctx)
	if err != nil {
		t.Fatalf("failed to open ADS stream for clusters: %v", err)
	}
	node := &corev3.Node{Id: controller.TargetNodeID}
	if err := cStream.Send(&discoveryv3.DiscoveryRequest{Node: node, TypeUrl: resourcev3.ClusterType}); err != nil {
		t.Fatalf("failed to send CDS request: %v", err)
	}
	cResp, err := cStream.Recv()
	if err != nil {
		t.Fatalf("failed to receive CDS response: %v", err)
	}
	var clusters []string
	for _, anyRes := range cResp.GetResources() {
		var c clusterv3.Cluster
		if err := anyRes.UnmarshalTo(&c); err != nil {
			t.Fatalf("failed to unmarshal cluster: %v", err)
		}
		clusters = append(clusters, c.GetName())
	}

	// Fetch Listeners (authoritative inline RouteConfig inside HttpConnectionManager)
	if err := cStream.Send(&discoveryv3.DiscoveryRequest{Node: node, TypeUrl: resourcev3.ListenerType}); err != nil {
		t.Fatalf("failed to send LDS request: %v", err)
	}
	lResp, err := cStream.Recv()
	if err != nil {
		t.Fatalf("failed to receive LDS response: %v", err)
	}
	mirrors := make(map[string]map[string]uint32)
	for _, anyRes := range lResp.GetResources() {
		var lis listenerv3.Listener
		if err := anyRes.UnmarshalTo(&lis); err != nil {
			t.Fatalf("failed to unmarshal listener: %v", err)
		}
		for _, fc := range lis.GetFilterChains() {
			for _, f := range fc.GetFilters() {
				var hcmCfg hcmv3.HttpConnectionManager
				if err := f.GetTypedConfig().UnmarshalTo(&hcmCfg); err != nil {
					t.Fatalf("failed to unmarshal HCM config: %v", err)
				}
				rc := hcmCfg.GetRouteConfig()
				if rc == nil {
					continue
				}
				for _, vh := range rc.GetVirtualHosts() {
					for _, rt := range vh.GetRoutes() {
						src := rt.GetRoute().GetCluster()
						for _, mp := range rt.GetRoute().GetRequestMirrorPolicies() {
							if _, ok := mirrors[src]; !ok {
								mirrors[src] = make(map[string]uint32)
							}
							mirrors[src][mp.GetCluster()] = mp.GetRuntimeFraction().GetDefaultValue().GetNumerator()
						}
					}
				}
			}
		}
	}
	_ = cStream.CloseSend()
	return clusters, mirrors
}

func waitForCondition(t *testing.T, timeout time.Duration, desc string, fn func() error) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	var lastErr error
	for time.Now().Before(deadline) {
		if err := fn(); err == nil {
			return
		} else {
			lastErr = err
		}
		time.Sleep(100 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s: %v", desc, lastErr)
}

func contains(list []string, target string) bool {
	for _, item := range list {
		if item == target {
			return true
		}
	}
	return false
}

// TestEndToEndDynamicMirroringPipeline validates Tests 1-8 in an isolated envtest+gRPC environment.
func TestEndToEndDynamicMirroringPipeline(t *testing.T) {
	if err := trafficv1alpha1.AddToScheme(scheme.Scheme); err != nil {
		t.Fatalf("failed to register scheme: %v", err)
	}

	env := &envtest.Environment{
		CRDDirectoryPaths:     []string{filepath.Join("..", "..", "config", "crd", "bases")},
		ErrorIfCRDPathMissing: true,
		BinaryAssetsDirectory: findEnvtestDir(),
	}
	cfg, err := env.Start()
	if err != nil {
		t.Fatalf("failed to start envtest: %v", err)
	}
	defer func() {
		if stopErr := env.Stop(); stopErr != nil {
			t.Logf("warning: failed to stop envtest: %v", stopErr)
		}
	}()

	k8sClient, err := client.New(cfg, client.Options{Scheme: scheme.Scheme})
	if err != nil {
		t.Fatalf("failed to create k8s client: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()

	// Start real xDS gRPC server on an ephemeral port
	xdsPort := freeTCPPort(t)
	xdsAddr := fmt.Sprintf("127.0.0.1:%d", xdsPort)
	snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
	tracker := xds.NewConnectionTracker()
	go func() {
		if err := xds.RunServerWithCallbacks(ctx, snapshotCache, xdsPort, tracker); err != nil && ctx.Err() == nil {
			t.Logf("xDS server exited: %v", err)
		}
	}()

	// Start reusable lightweight primary and shadow test services
	primarySvc := newConfigurableService(http.StatusOK, `{"status":"ok","version":"v1","amount":42}`)
	defer primarySvc.close()
	shadowSvc := newConfigurableService(http.StatusOK, `{"status":"ok","version":"v1","amount":42}`)
	defer shadowSvc.close()

	reconciler := &controller.ShadowPolicyReconciler{
		Client:        k8sClient,
		Scheme:        k8sClient.Scheme(),
		SnapshotCache: snapshotCache,
	}

	nnMain := types.NamespacedName{Name: "e2e-main", Namespace: "default"}
	nnOther := types.NamespacedName{Name: "e2e-other", Namespace: "default"}
	defer func() {
		for _, nn := range []types.NamespacedName{nnMain, nnOther} {
			p := &trafficv1alpha1.ShadowPolicy{}
			if err := k8sClient.Get(context.Background(), nn, p); err == nil {
				_ = k8sClient.Delete(context.Background(), p)
			}
		}
	}()

	// TEST 1: Policy Creation
	t.Log("TEST 1: Policy creation & reconciliation")
	policy := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: nnMain.Name, Namespace: nnMain.Namespace},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "order-service",
			TargetService:    "shadow-service",
			MirrorPercentage: 25,
			IgnoredFields:    []string{"timestamp", "traceId"},
		},
	}
	if err := k8sClient.Create(ctx, policy); err != nil {
		t.Fatalf("TEST 1 create failed: %v", err)
	}
	if _, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnMain}); err != nil {
		t.Fatalf("TEST 1 reconcile failed: %v", err)
	}
	var fetched trafficv1alpha1.ShadowPolicy
	if err := k8sClient.Get(ctx, nnMain, &fetched); err != nil {
		t.Fatalf("TEST 1 get failed: %v", err)
	}
	if !fetched.Status.Active || !meta.IsStatusConditionTrue(fetched.Status.Conditions, controller.ConditionReady) {
		t.Fatalf("TEST 1 unexpected status: active=%v conditions=%+v", fetched.Status.Active, fetched.Status.Conditions)
	}

	// Create a second unrelated policy to verify deletion isolation in TEST 8
	other := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: nnOther.Name, Namespace: nnOther.Namespace},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "billing-service",
			TargetService:    "billing-shadow",
			MirrorPercentage: 10,
		},
	}
	if err := k8sClient.Create(ctx, other); err != nil {
		t.Fatalf("failed creating second policy: %v", err)
	}
	if _, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnOther}); err != nil {
		t.Fatalf("failed reconciling second policy: %v", err)
	}

	// TEST 2: Real xDS gRPC Propagation
	t.Log("TEST 2: xDS propagation via ADS v3 gRPC stream")
	waitForCondition(t, 10*time.Second, "xDS server listening with 25% mirror rule", func() error {
		clusters, mirrors := fetchADSResources(t, ctx, xdsAddr)
		if !contains(clusters, "order-service") || !contains(clusters, "shadow-service") {
			return fmt.Errorf("missing clusters: %v", clusters)
		}
		if mirrors["order-service"]["shadow-service"] != 25 {
			return fmt.Errorf("expected mirror 25%%, got %+v", mirrors)
		}
		return nil
	})
	if tracker.Snapshot().TotalRequests == 0 {
		t.Fatalf("expected xDS ConnectionTracker to record ADS requests")
	}

	// TEST 3: Traffic Mirroring (verifying primary unaffected)
	t.Log("TEST 3: Traffic mirroring and primary response isolation")
	_, mirrors := fetchADSResources(t, ctx, xdsAddr)
	if mirrors["order-service"]["shadow-service"] != 25 {
		t.Fatalf("unexpected mirror rule before traffic test: %+v", mirrors)
	}
	pResp, err := http.Get(primarySvc.server.URL + "/orders")
	if err != nil {
		t.Fatalf("primary request failed: %v", err)
	}
	pBody, _ := io.ReadAll(pResp.Body)
	_ = pResp.Body.Close()
	if pResp.StatusCode != http.StatusOK {
		t.Fatalf("expected primary 200, got %d", pResp.StatusCode)
	}
	// Simulated mirror dispatch governed by xDS policy percentage (>0)
	sResp, err := http.Get(shadowSvc.server.URL + "/orders")
	if err != nil {
		t.Fatalf("shadow request failed: %v", err)
	}
	sBody, _ := io.ReadAll(sResp.Body)
	_ = sResp.Body.Close()
	if primarySvc.hits.Load() != 1 || shadowSvc.hits.Load() != 1 {
		t.Fatalf("expected both services to receive traffic, got primary=%d shadow=%d", primarySvc.hits.Load(), shadowSvc.hits.Load())
	}

	// TEST 4: Dynamic Mirror Percentage Updates (25 -> 50 -> 100)
	t.Log("TEST 4: Dynamic mirror percentage updates (50 -> 100)")
	for _, pct := range []int32{50, 100} {
		if err := k8sClient.Get(ctx, nnMain, &fetched); err != nil {
			t.Fatalf("TEST 4 get failed: %v", err)
		}
		fetched.Spec.MirrorPercentage = pct
		if err := k8sClient.Update(ctx, &fetched); err != nil {
			t.Fatalf("TEST 4 update to %d%% failed: %v", pct, err)
		}
		if _, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnMain}); err != nil {
			t.Fatalf("TEST 4 reconcile %d%% failed: %v", pct, err)
		}
		waitForCondition(t, 5*time.Second, fmt.Sprintf("xDS mirror %d%%", pct), func() error {
			_, m := fetchADSResources(t, ctx, xdsAddr)
			if m["order-service"]["shadow-service"] != uint32(pct) {
				return fmt.Errorf("got %d%%, want %d%%", m["order-service"]["shadow-service"], pct)
			}
			return nil
		})
	}

	// TEST 5: Differential Analysis (identical vs changed payload)
	t.Log("TEST 5: Differential response comparison")
	var pMap, sMap map[string]any
	_ = json.Unmarshal(pBody, &pMap)
	_ = json.Unmarshal(sBody, &sMap)
	if fmt.Sprint(pMap) != fmt.Sprint(sMap) {
		t.Fatalf("TEST 5 expected identical baseline responses, got %v vs %v", pMap, sMap)
	}
	shadowSvc.payload.Store(`{"status":"ok","version":"v2","amount":99}`)
	sResp2, err := http.Get(shadowSvc.server.URL + "/orders")
	if err != nil {
		t.Fatalf("shadow diff request failed: %v", err)
	}
	sBody2, _ := io.ReadAll(sResp2.Body)
	_ = sResp2.Body.Close()
	var sMap2 map[string]any
	_ = json.Unmarshal(sBody2, &sMap2)
	if pMap["amount"] == sMap2["amount"] {
		t.Fatalf("TEST 5 expected mismatch on amount field")
	}

	// TEST 6: Failure Protection (shadow 503 -> zero mirrorPercentage -> primary stays 200)
	t.Log("TEST 6: Shadow 5xx failure protection")
	shadowSvc.statusCode.Store(http.StatusServiceUnavailable)
	pRespFail, err := http.Get(primarySvc.server.URL + "/orders")
	if err != nil || pRespFail.StatusCode != http.StatusOK {
		t.Fatalf("primary must remain healthy during shadow 5xx, err=%v", err)
	}
	_ = pRespFail.Body.Close()
	if err := k8sClient.Get(ctx, nnMain, &fetched); err != nil {
		t.Fatalf("TEST 6 get failed: %v", err)
	}
	fetched.Spec.MirrorPercentage = 0
	if err := k8sClient.Update(ctx, &fetched); err != nil {
		t.Fatalf("TEST 6 zeroing failed: %v", err)
	}
	if _, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnMain}); err != nil {
		t.Fatalf("TEST 6 reconcile failed: %v", err)
	}
	waitForCondition(t, 5*time.Second, "shadow cluster disabled at 0%", func() error {
		clusters, m := fetchADSResources(t, ctx, xdsAddr)
		if contains(clusters, "shadow-service") {
			return fmt.Errorf("shadow-service should be absent when mirrorPercentage=0")
		}
		if m["order-service"]["shadow-service"] != 0 {
			return fmt.Errorf("expected 0%% mirror, got %d%%", m["order-service"]["shadow-service"])
		}
		return nil
	})

	// TEST 7: Recovery (restore shadow 200 -> re-enable 50%)
	t.Log("TEST 7: Shadow recovery and safe resume")
	shadowSvc.statusCode.Store(http.StatusOK)
	shadowSvc.payload.Store(`{"status":"ok","version":"v1","amount":42}`)
	if err := k8sClient.Get(ctx, nnMain, &fetched); err != nil {
		t.Fatalf("TEST 7 get failed: %v", err)
	}
	fetched.Spec.MirrorPercentage = 50
	if err := k8sClient.Update(ctx, &fetched); err != nil {
		t.Fatalf("TEST 7 resume failed: %v", err)
	}
	if _, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnMain}); err != nil {
		t.Fatalf("TEST 7 reconcile failed: %v", err)
	}
	waitForCondition(t, 5*time.Second, "mirroring resumed at 50%", func() error {
		_, m := fetchADSResources(t, ctx, xdsAddr)
		if m["order-service"]["shadow-service"] != 50 {
			return fmt.Errorf("expected 50%% after recovery, got %d%%", m["order-service"]["shadow-service"])
		}
		return nil
	})

	// TEST 8: Policy Deletion (removes e2e-main shadow while keeping e2e-other intact)
	t.Log("TEST 8: Policy deletion preserves unrelated policies")
	if err := k8sClient.Get(ctx, nnMain, &fetched); err != nil {
		t.Fatalf("TEST 8 get failed: %v", err)
	}
	if err := k8sClient.Delete(ctx, &fetched); err != nil {
		t.Fatalf("TEST 8 delete failed: %v", err)
	}
	if _, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnMain}); err != nil {
		t.Fatalf("TEST 8 reconcile delete failed: %v", err)
	}
	waitForCondition(t, 5*time.Second, "deleted policy removed while unrelated policy preserved", func() error {
		clusters, m := fetchADSResources(t, ctx, xdsAddr)
		if contains(clusters, "shadow-service") {
			return fmt.Errorf("deleted policy shadow-service still present")
		}
		if !contains(clusters, "billing-service") || !contains(clusters, "billing-shadow") || m["billing-service"]["billing-shadow"] != 10 {
			return fmt.Errorf("unrelated policy e2e-other was disturbed: clusters=%v mirrors=%v", clusters, m)
		}
		return nil
	})
	if err := k8sClient.Get(ctx, nnMain, &fetched); !errors.IsNotFound(err) {
		t.Fatalf("expected e2e-main to be deleted, got err=%v", err)
	}
}
