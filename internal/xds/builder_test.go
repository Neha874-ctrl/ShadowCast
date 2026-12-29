package xds

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	cluster "github.com/envoyproxy/go-control-plane/envoy/config/cluster/v3"
	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	endpoint "github.com/envoyproxy/go-control-plane/envoy/config/endpoint/v3"
	listener "github.com/envoyproxy/go-control-plane/envoy/config/listener/v3"
	route "github.com/envoyproxy/go-control-plane/envoy/config/route/v3"
	hcm "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/network/http_connection_manager/v3"
	discoverygrpc "github.com/envoyproxy/go-control-plane/envoy/service/discovery/v3"
	resource "github.com/envoyproxy/go-control-plane/pkg/resource/v3"
	"github.com/envoyproxy/go-control-plane/pkg/wellknown"
	"google.golang.org/genproto/googleapis/rpc/status"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
)

func TestBuildSnapshot_K8sMode(t *testing.T) {
	t.Setenv("UPSTREAM_MODE", "")
	t.Setenv("ENVOY_LISTENER_PORT", "")

	policy := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-policy",
			Namespace: "default",
		},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "order-service",
			TargetService:    "shadow-service",
			MirrorPercentage: 50,
		},
	}

	snapshot, err := BuildSnapshot("v1", policy)
	if err != nil {
		t.Fatalf("unexpected error building snapshot: %v", err)
	}

	clusters := snapshot.GetResources(resource.ClusterType)
	if len(clusters) != 2 {
		t.Fatalf("expected 2 clusters, got %d", len(clusters))
	}

	primary := clusters["order-service"].(*cluster.Cluster)
	if primary.ClusterDiscoveryType.(*cluster.Cluster_Type).Type != cluster.Cluster_LOGICAL_DNS {
		t.Errorf("expected primary cluster discovery type LOGICAL_DNS, got %v", primary.ClusterDiscoveryType)
	}
	if primary.DnsLookupFamily != cluster.Cluster_V4_ONLY {
		t.Errorf("expected DnsLookupFamily V4_ONLY, got %v", primary.DnsLookupFamily)
	}

	addr := primary.LoadAssignment.Endpoints[0].LbEndpoints[0].HostIdentifier.(*endpoint.LbEndpoint_Endpoint).Endpoint.Address.Address.(*core.Address_SocketAddress).SocketAddress
	if addr.Address != "order-service.default.svc.cluster.local" {
		t.Errorf("expected FQDN order-service.default.svc.cluster.local, got %s", addr.Address)
	}
	if addr.GetPortValue() != 8080 {
		t.Errorf("expected port 8080, got %d", addr.GetPortValue())
	}

	shadow := clusters["shadow-service"].(*cluster.Cluster)
	shadowAddr := shadow.LoadAssignment.Endpoints[0].LbEndpoints[0].HostIdentifier.(*endpoint.LbEndpoint_Endpoint).Endpoint.Address.Address.(*core.Address_SocketAddress).SocketAddress
	if shadowAddr.Address != "shadow-service.default.svc.cluster.local" {
		t.Errorf("expected FQDN shadow-service.default.svc.cluster.local, got %s", shadowAddr.Address)
	}

	routes := snapshot.GetResources(resource.RouteType)
	routeCfg, ok := routes["local_route"].(*route.RouteConfiguration)
	if !ok || len(routeCfg.VirtualHosts) == 0 {
		t.Fatalf("expected valid route config local_route")
	}

	// Verify auth/cookie stripping defaults to enabled
	strip := routeCfg.VirtualHosts[0].Routes[0].RequestHeadersToRemove
	if len(strip) != 2 || strip[0] != "authorization" || strip[1] != "cookie" {
		t.Errorf("expected authorization and cookie in RequestHeadersToRemove, got %v", strip)
	}

	listeners := snapshot.GetResources(resource.ListenerType)
	ingress, ok := listeners["ingress_listener"].(*listener.Listener)
	if !ok {
		t.Fatalf("expected listener ingress_listener")
	}
	sockAddr := ingress.Address.Address.(*core.Address_SocketAddress).SocketAddress
	if sockAddr.GetPortValue() != 10000 {
		t.Errorf("expected default listener port 10000, got %d", sockAddr.GetPortValue())
	}

	filter := ingress.FilterChains[0].Filters[0]
	if filter.Name != wellknown.HTTPConnectionManager {
		t.Errorf("expected filter name %s, got %s", wellknown.HTTPConnectionManager, filter.Name)
	}
	var hcmConfig hcm.HttpConnectionManager
	if err := filter.ConfigType.(*listener.Filter_TypedConfig).TypedConfig.UnmarshalTo(&hcmConfig); err != nil {
		t.Fatalf("failed to unmarshal HCM config: %v", err)
	}
	if hcmConfig.GetRouteConfig() == nil || hcmConfig.GetRouteConfig().Name != "local_route" {
		t.Fatalf("expected inline RouteConfig local_route")
	}
}

func TestBuildSnapshot_HostMode(t *testing.T) {
	t.Setenv("UPSTREAM_MODE", "host")
	t.Setenv("HOST_GATEWAY_IP", "172.19.0.1")

	policy := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-policy",
			Namespace: "default",
		},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "order-service",
			TargetService:    "shadow-service",
			MirrorPercentage: 100,
		},
	}

	snapshot, err := BuildSnapshot("v2", policy)
	if err != nil {
		t.Fatalf("unexpected error building snapshot: %v", err)
	}

	clusters := snapshot.GetResources(resource.ClusterType)
	primary := clusters["order-service"].(*cluster.Cluster)
	if primary.ClusterDiscoveryType.(*cluster.Cluster_Type).Type != cluster.Cluster_STATIC {
		t.Errorf("expected STATIC discovery type in host mode, got %v", primary.ClusterDiscoveryType)
	}
	primaryAddr := primary.LoadAssignment.Endpoints[0].LbEndpoints[0].HostIdentifier.(*endpoint.LbEndpoint_Endpoint).Endpoint.Address.Address.(*core.Address_SocketAddress).SocketAddress
	if primaryAddr.Address != "172.19.0.1" || primaryAddr.GetPortValue() != 8081 {
		t.Errorf("unexpected primary endpoint %s:%d", primaryAddr.Address, primaryAddr.GetPortValue())
	}
	shadow := clusters["shadow-service"].(*cluster.Cluster)
	shadowAddr := shadow.LoadAssignment.Endpoints[0].LbEndpoints[0].HostIdentifier.(*endpoint.LbEndpoint_Endpoint).Endpoint.Address.Address.(*core.Address_SocketAddress).SocketAddress
	if shadowAddr.Address != "172.19.0.1" || shadowAddr.GetPortValue() != 8082 {
		t.Errorf("unexpected shadow endpoint %s:%d", shadowAddr.Address, shadowAddr.GetPortValue())
	}
}

func TestBuildMultiPolicySnapshot_PreservesConcurrentPolicies(t *testing.T) {
	p1 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "p1", Namespace: "default", ResourceVersion: "1"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "order-service",
			TargetService:    "shadow-v1",
			MirrorPercentage: 25,
		},
	}
	p2 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "p2", Namespace: "default", ResourceVersion: "2"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "order-service",
			TargetService:    "shadow-v2",
			MirrorPercentage: 50,
		},
	}
	p3 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "p3", Namespace: "payments", ResourceVersion: "3"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "billing-service",
			TargetService:    "billing-shadow",
			MirrorPercentage: 10,
			Headers:          []trafficv1alpha1.HeaderMatch{{Name: "X-Canary", Exact: "true"}},
		},
	}

	opts := SnapshotOptions{ListenerPort: 10001, DefaultNamespace: "default", DefaultPrimaryService: "order-service", PrimaryPort: 8080, TargetPort: 8080}
	snap, err := BuildMultiPolicySnapshotWithOptions("v-multi", []*trafficv1alpha1.ShadowPolicy{p1, p2, p3}, opts)
	if err != nil {
		t.Fatalf("BuildMultiPolicySnapshotWithOptions failed: %v", err)
	}

	clusters := snap.GetResources(resource.ClusterType)
	for _, want := range []string{"order-service", "shadow-v1", "shadow-v2", "billing-service", "billing-shadow"} {
		if _, ok := clusters[want]; !ok {
			t.Errorf("expected cluster %q in multi-policy snapshot", want)
		}
	}

	rc := snap.GetResources(resource.RouteType)["local_route"].(*route.RouteConfiguration)
	vhRoutes := rc.VirtualHosts[0].Routes
	// Header-matched route must come before catch-all routes
	if len(vhRoutes[0].Match.Headers) != 1 || vhRoutes[0].Match.Headers[0].Name != "X-Canary" {
		t.Errorf("expected header-matched route first, got %s", vhRoutes[0].Name)
	}
	//order-service catch-all should carry BOTH shadow-v1 (25%) and shadow-v2 (50%) mirrors
	foundMerged := false
	for _, r := range vhRoutes {
		if r.GetRoute().GetCluster() == "order-service" && len(r.GetRoute().GetRequestMirrorPolicies()) == 2 {
			foundMerged = true
		}
	}
	if !foundMerged {
		t.Errorf("expected merged order-service route with 2 mirror policies")
	}

	// Verify listener port respected custom option
	lis := snap.GetResources(resource.ListenerType)["ingress_listener"].(*listener.Listener)
	if lis.Address.GetSocketAddress().GetPortValue() != 10001 {
		t.Errorf("expected listener port 10001, got %d", lis.Address.GetSocketAddress().GetPortValue())
	}
}

func TestBuildMultiPolicySnapshot_DynamicMirrorPercentageProgression(t *testing.T) {
	percentages := []int32{5, 10, 25, 50, 100, 0}
	opts := DefaultSnapshotOptions()
	var prevVersion string
	for _, pct := range percentages {
		p := &trafficv1alpha1.ShadowPolicy{
			ObjectMeta: metav1.ObjectMeta{Name: "dyn", Namespace: "default", ResourceVersion: "1"},
			Spec: trafficv1alpha1.ShadowPolicySpec{
				SourceService:    "order-service",
				TargetService:    "shadow-service",
				MirrorPercentage: pct,
			},
		}
		ver := ComputeSnapshotVersion([]*trafficv1alpha1.ShadowPolicy{p}, opts)
		if ver == prevVersion {
			t.Fatalf("expected version change for mirrorPercentage=%d", pct)
		}
		prevVersion = ver

		snap, err := BuildMultiPolicySnapshotWithOptions(ver, []*trafficv1alpha1.ShadowPolicy{p}, opts)
		if err != nil {
			t.Fatalf("failed for mirrorPercentage=%d: %v", pct, err)
		}
		rc := snap.GetResources(resource.RouteType)["local_route"].(*route.RouteConfiguration)
		mirrors := rc.VirtualHosts[0].Routes[0].GetRoute().GetRequestMirrorPolicies()
		clusters := snap.GetResources(resource.ClusterType)
		if pct == 0 {
			if len(mirrors) != 0 {
				t.Errorf("expected 0 mirror policies at 0%%, got %d", len(mirrors))
			}
			if _, ok := clusters["shadow-service"]; ok {
				t.Errorf("expected shadow-service cluster omitted when mirrorPercentage=0")
			}
		} else {
			if len(mirrors) != 1 || mirrors[0].GetRuntimeFraction().GetDefaultValue().GetNumerator() != uint32(pct) {
				t.Errorf("expected mirror percentage %d, got %v", pct, mirrors)
			}
			if _, ok := clusters["shadow-service"]; !ok {
				t.Errorf("expected shadow-service cluster present at %d%%", pct)
			}
		}
	}
}

func TestValidatePolicy_RejectsInvalidSpecs(t *testing.T) {
	cases := []struct {
		name   string
		policy *trafficv1alpha1.ShadowPolicy
	}{
		{"nil", nil},
		{"empty source", &trafficv1alpha1.ShadowPolicy{Spec: trafficv1alpha1.ShadowPolicySpec{TargetService: "shadow", MirrorPercentage: 10}}},
		{"empty target", &trafficv1alpha1.ShadowPolicy{Spec: trafficv1alpha1.ShadowPolicySpec{SourceService: "order", MirrorPercentage: 10}}},
		{"negative pct", &trafficv1alpha1.ShadowPolicy{Spec: trafficv1alpha1.ShadowPolicySpec{SourceService: "order", TargetService: "shadow", MirrorPercentage: -5}}},
		{"pct over 100", &trafficv1alpha1.ShadowPolicy{Spec: trafficv1alpha1.ShadowPolicySpec{SourceService: "order", TargetService: "shadow", MirrorPercentage: 120}}},
		{"url in source", &trafficv1alpha1.ShadowPolicy{Spec: trafficv1alpha1.ShadowPolicySpec{SourceService: "http://order", TargetService: "shadow", MirrorPercentage: 10}}},
		{"blank header name", &trafficv1alpha1.ShadowPolicy{Spec: trafficv1alpha1.ShadowPolicySpec{SourceService: "order", TargetService: "shadow", MirrorPercentage: 10, Headers: []trafficv1alpha1.HeaderMatch{{Name: "  "}}}}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := ValidatePolicy(tc.policy); err == nil {
				t.Errorf("expected validation error for case %q, got nil", tc.name)
			}
		})
	}
}

func TestComputeSnapshotVersion_ChangesOnIgnoredFieldsAndTarget(t *testing.T) {
	opts := DefaultSnapshotOptions()
	base := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "p", Namespace: "default", ResourceVersion: "1"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "order-service",
			TargetService:    "shadow-a",
			MirrorPercentage: 25,
			IgnoredFields:    []string{"timestamp"},
		},
	}
	vBase := ComputeSnapshotVersion([]*trafficv1alpha1.ShadowPolicy{base}, opts)
	vSame := ComputeSnapshotVersion([]*trafficv1alpha1.ShadowPolicy{base}, opts)
	if vBase != vSame {
		t.Fatalf("expected deterministic version, got %s vs %s", vBase, vSame)
	}

	diffIgnored := base.DeepCopy()
	diffIgnored.Spec.IgnoredFields = []string{"timestamp", "traceId"}
	if ComputeSnapshotVersion([]*trafficv1alpha1.ShadowPolicy{diffIgnored}, opts) == vBase {
		t.Errorf("expected version change when ignoredFields changes")
	}

	diffTarget := base.DeepCopy()
	diffTarget.Spec.TargetService = "shadow-b"
	if ComputeSnapshotVersion([]*trafficv1alpha1.ShadowPolicy{diffTarget}, opts) == vBase {
		t.Errorf("expected version change when targetService changes")
	}
}

func TestVerifyEnvoyConfig_MatchesAndDetectsDrift(t *testing.T) {
	payload := map[string]any{
		"configs": []map[string]any{
			{
				"@type": "type.googleapis.com/envoy.admin.v3.ClustersConfigDump",
				"dynamic_active_clusters": []map[string]any{
					{"version_info": "v-abc", "cluster": map[string]any{"name": "order-service"}},
					{"version_info": "v-abc", "cluster": map[string]any{"name": "shadow-service"}},
				},
			},
			{
				"@type": "type.googleapis.com/envoy.admin.v3.ListenersConfigDump",
				"dynamic_listeners": []map[string]any{
					{
						"active_state": map[string]any{
							"version_info": "v-abc",
							"listener": map[string]any{
								"filter_chains": []map[string]any{
									{
										"filters": []map[string]any{
											{
												"typed_config": map[string]any{
													"route_config": map[string]any{
														"virtual_hosts": []map[string]any{
															{
																"routes": []map[string]any{
																	{
																		"route": map[string]any{
																			"cluster": "order-service",
																			"request_mirror_policies": []map[string]any{
																				{
																					"cluster": "shadow-service",
																					"runtime_fraction": map[string]any{
																						"default_value": map[string]any{"numerator": 25},
																					},
																				},
																			},
																		},
																	},
																},
															},
														},
													},
												},
											},
										},
									},
								},
							},
						},
					},
				},
			},
		},
	}

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/config_dump" {
			http.NotFound(w, r)
			return
		}
		_ = json.NewEncoder(w).Encode(payload)
	}))
	defer srv.Close()

	res, err := VerifyEnvoyConfig(context.Background(), srv.URL, []ExpectedMirrorRule{
		{SourceCluster: "order-service", TargetCluster: "shadow-service", MirrorPercentage: 25},
	})
	if err != nil {
		t.Fatalf("expected Envoy verification to succeed, got %v", err)
	}
	if res.ClusterVersion != "v-abc" || res.ObservedMirrors["order-service"]["shadow-service"] != 25 {
		t.Errorf("unexpected verification result: %+v", res)
	}

	if _, err := VerifyEnvoyConfig(context.Background(), srv.URL, []ExpectedMirrorRule{
		{SourceCluster: "order-service", TargetCluster: "shadow-service", MirrorPercentage: 50},
	}); err == nil {
		t.Errorf("expected mismatch error when expecting 50%% but Envoy has 25%%")
	}

	if _, err := VerifyEnvoyConfig(context.Background(), srv.URL, []ExpectedMirrorRule{
		{SourceCluster: "order-service", TargetCluster: "shadow-service", MirrorPercentage: 0},
	}); err == nil {
		t.Errorf("expected mismatch error when expecting 0%% but Envoy still mirrors at 25%%")
	}
}

func TestConnectionTracker_TracksReconnectAndNacks(t *testing.T) {
	tr := NewConnectionTracker()
	_ = tr.OnStreamOpen(context.Background(), 1, resource.ClusterType)
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "shadowcast-envoy"},
		VersionInfo: "v-1",
	})
	stats := tr.Snapshot()
	if stats.ActiveStreams != 1 || stats.LastNodeID != "shadowcast-envoy" || stats.LastVersion != "v-1" {
		t.Fatalf("unexpected stats after open: %+v", stats)
	}

	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "shadowcast-envoy"},
		ErrorDetail: &status.Status{Message: "bad route"},
	})
	tr.OnStreamClosed(1, &core.Node{Id: "shadowcast-envoy"})
	stats = tr.Snapshot()
	if stats.ActiveStreams != 0 || stats.TotalNacks != 1 || stats.LastError != "bad route" {
		t.Fatalf("unexpected stats after nack+close: %+v", stats)
	}

	// Reconnect
	_ = tr.OnStreamOpen(context.Background(), 2, resource.ClusterType)
	if tr.Snapshot().ActiveStreams != 1 {
		t.Fatalf("expected active stream count 1 after reconnect")
	}
}

func TestMakeHTTPListenerAndRouteConfig(t *testing.T) {
	policy := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-listener-policy",
			Namespace: "test-ns",
		},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "test-source-svc",
			TargetService:    "test-target-svc",
			MirrorPercentage: 50,
		},
	}

	routeCfg := makeRouteConfig("local_route", policy)
	if routeCfg == nil || routeCfg.Name != "local_route" {
		t.Fatalf("makeRouteConfig failed, got %v", routeCfg)
	}

	l, err := makeHTTPListener("ingress_listener", 10000, routeCfg)
	if err != nil {
		t.Fatalf("makeHTTPListener failed: %v", err)
	}
	if l.Name != "ingress_listener" {
		t.Errorf("expected listener name ingress_listener, got %s", l.Name)
	}
}
