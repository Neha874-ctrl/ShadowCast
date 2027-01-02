package xds

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"

	cluster "github.com/envoyproxy/go-control-plane/envoy/config/cluster/v3"
	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	endpoint "github.com/envoyproxy/go-control-plane/envoy/config/endpoint/v3"
	listener "github.com/envoyproxy/go-control-plane/envoy/config/listener/v3"
	route "github.com/envoyproxy/go-control-plane/envoy/config/route/v3"
	hcm "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/network/http_connection_manager/v3"
	discoverygrpc "github.com/envoyproxy/go-control-plane/envoy/service/discovery/v3"
	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resource "github.com/envoyproxy/go-control-plane/pkg/resource/v3"
	"google.golang.org/genproto/googleapis/rpc/status"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
)

// inlineRouteConfig extracts the authoritative RouteConfiguration embedded in ingress_listener.
func inlineRouteConfig(t *testing.T, snap cachev3.ResourceSnapshot) *route.RouteConfiguration {
	t.Helper()
	if len(snap.GetResources(resource.RouteType)) != 0 {
		t.Fatalf("expected 0 standalone RouteType resources in inline route mode, got %d", len(snap.GetResources(resource.RouteType)))
	}
	lisRes, ok := snap.GetResources(resource.ListenerType)["ingress_listener"]
	if !ok {
		t.Fatalf("missing ingress_listener in snapshot")
	}
	lis := lisRes.(*listener.Listener)
	var hcmConfig hcm.HttpConnectionManager
	if err := lis.FilterChains[0].Filters[0].GetTypedConfig().UnmarshalTo(&hcmConfig); err != nil {
		t.Fatalf("failed to unmarshal HCM config: %v", err)
	}
	rc := hcmConfig.GetRouteConfig()
	if rc == nil {
		t.Fatalf("expected inline RouteConfig inside HCM, got nil")
	}
	return rc
}

func TestBuildSnapshot_ZeroPoliciesProducesSafeBaseline(t *testing.T) {
	t.Setenv("DEFAULT_PRIMARY_SERVICE", "")
	t.Setenv("UPSTREAM_MODE", "")

	snap, ver, err := BuildSnapshotFromPolicies(nil)
	if err != nil {
		t.Fatalf("unexpected error building baseline snapshot: %v", err)
	}
	if ver == "" {
		t.Fatalf("expected non-empty snapshot version")
	}

	clusters := snap.GetResources(resource.ClusterType)
	if len(clusters) != 0 {
		t.Fatalf("expected 0 clusters in baseline snapshot (no hardcoded order-service), got %d: %v", len(clusters), clusters)
	}
	if _, hasOrder := clusters["order-service"]; hasOrder {
		t.Fatalf("fallback snapshot must not depend on order-service")
	}
	if _, hasDiff := clusters["diferencia-service"]; hasDiff {
		t.Fatalf("fallback snapshot must not depend on diferencia-service")
	}
	if err := snap.(*cachev3.Snapshot).Consistent(); err != nil {
		t.Fatalf("baseline snapshot failed go-control-plane Consistent() check: %v", err)
	}
	if err := ValidateSnapshot(snap); err != nil {
		t.Fatalf("baseline snapshot failed validation: %v", err)
	}

	// Deterministic version and structure across repeated calls
	snap2, ver2, err := BuildSnapshotFromPolicies(nil)
	if err != nil {
		t.Fatalf("second baseline snapshot failed: %v", err)
	}
	if ver2 != ver || len(snap2.GetResources(resource.ClusterType)) != 0 {
		t.Fatalf("expected deterministic baseline snapshot, got ver=%s vs %s", ver, ver2)
	}

	rc := inlineRouteConfig(t, snap)
	if len(rc.VirtualHosts) != 1 || rc.VirtualHosts[0].Name != "shadowcast_baseline_vh" {
		t.Fatalf("expected shadowcast_baseline_vh, got %+v", rc.VirtualHosts)
	}
	direct := rc.VirtualHosts[0].Routes[0].GetDirectResponse()
	if direct == nil || direct.Status != 503 {
		t.Fatalf("expected 503 direct_response baseline route, got %+v", rc.VirtualHosts[0].Routes[0])
	}
	if rc.VirtualHosts[0].Routes[0].GetRoute() != nil {
		t.Fatalf("baseline route must not forward to any upstream cluster")
	}
}

func TestBuildSnapshot_K8sMode(t *testing.T) {
	t.Setenv("UPSTREAM_MODE", "")
	t.Setenv("ENVOY_LISTENER_PORT", "")
	t.Setenv("DEFAULT_PRIMARY_SERVICE", "")

	policy := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "test-policy", Namespace: "default"},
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
		t.Errorf("expected LOGICAL_DNS, got %v", primary.ClusterDiscoveryType)
	}
	addr := primary.LoadAssignment.Endpoints[0].LbEndpoints[0].HostIdentifier.(*endpoint.LbEndpoint_Endpoint).Endpoint.Address.Address.(*core.Address_SocketAddress).SocketAddress
	if addr.Address != "order-service.default.svc.cluster.local" || addr.GetPortValue() != 8080 {
		t.Errorf("unexpected primary address %s:%d", addr.Address, addr.GetPortValue())
	}

	routeCfg := inlineRouteConfig(t, snapshot)
	if len(routeCfg.VirtualHosts) != 1 || routeCfg.VirtualHosts[0].Domains[0] != "*" {
		t.Fatalf("single source policy should use wildcard vhost for localhost compat, got %+v", routeCfg.VirtualHosts)
	}
	strip := routeCfg.VirtualHosts[0].Routes[0].RequestHeadersToRemove
	if len(strip) != 2 || strip[0] != "authorization" || strip[1] != "cookie" {
		t.Errorf("expected authorization and cookie stripped, got %v", strip)
	}

	ingress := snapshot.GetResources(resource.ListenerType)["ingress_listener"].(*listener.Listener)
	if ingress.Address.GetSocketAddress().GetPortValue() != 10000 {
		t.Errorf("expected default listener port 10000, got %d", ingress.Address.GetSocketAddress().GetPortValue())
	}
	var hcmConfig hcm.HttpConnectionManager
	if err := ingress.FilterChains[0].Filters[0].GetTypedConfig().UnmarshalTo(&hcmConfig); err != nil {
		t.Fatalf("failed to unmarshal HCM config: %v", err)
	}
	if hcmConfig.GetRouteConfig().Name != "local_route" {
		t.Fatalf("expected inline RouteConfig local_route")
	}
}

func TestBuildSnapshot_HostMode(t *testing.T) {
	t.Setenv("UPSTREAM_MODE", "host")
	t.Setenv("HOST_GATEWAY_IP", "172.19.0.1")

	policy := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "test-policy", Namespace: "default"},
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

func TestBuildMultiPolicySnapshot_IsolatesDistinctSourcesIntoVirtualHosts(t *testing.T) {
	payment := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "payment-pol", Namespace: "default", ResourceVersion: "1"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "payment-primary",
			TargetService:    "payment-shadow",
			MirrorPercentage: 20,
		},
	}
	order := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "order-pol", Namespace: "default", ResourceVersion: "2"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "order-primary",
			TargetService:    "order-shadow",
			MirrorPercentage: 50,
		},
	}

	opts := SnapshotOptions{ListenerPort: 10001, DefaultNamespace: "default", PrimaryPort: 8080, TargetPort: 8080}
	snap1, err := BuildMultiPolicySnapshotWithOptions("v-1", []*trafficv1alpha1.ShadowPolicy{payment, order}, opts)
	if err != nil {
		t.Fatalf("failed building multi-policy snapshot: %v", err)
	}

	// Verify deterministic version regardless of input slice ordering
	vAB := ComputeSnapshotVersion([]*trafficv1alpha1.ShadowPolicy{payment, order}, opts)
	vBA := ComputeSnapshotVersion([]*trafficv1alpha1.ShadowPolicy{order, payment}, opts)
	if vAB != vBA {
		t.Fatalf("expected deterministic version across slice orders, got %s vs %s", vAB, vBA)
	}

	clusters := snap1.GetResources(resource.ClusterType)
	for _, want := range []string{"payment-primary", "payment-shadow", "order-primary", "order-shadow"} {
		if _, ok := clusters[want]; !ok {
			t.Errorf("missing expected cluster %q", want)
		}
	}

	rc := inlineRouteConfig(t, snap1)
	vhByName := make(map[string]*route.VirtualHost)
	for _, vh := range rc.VirtualHosts {
		if _, dup := vhByName[vh.Name]; dup {
			t.Fatalf("duplicate virtual host name %q", vh.Name)
		}
		vhByName[vh.Name] = vh
	}

	payVH := vhByName["shadowcast_vh_payment-primary"]
	if payVH == nil {
		t.Fatalf("expected dedicated virtual host for payment-primary")
	}
	if payVH.Routes[0].GetRoute().GetRequestMirrorPolicies()[0].GetRuntimeFraction().GetDefaultValue().GetNumerator() != 20 {
		t.Errorf("expected payment mirror 20%%")
	}

	ordVH := vhByName["shadowcast_vh_order-primary"]
	if ordVH == nil {
		t.Fatalf("expected dedicated virtual host for order-primary")
	}
	if ordVH.Routes[0].GetRoute().GetRequestMirrorPolicies()[0].GetRuntimeFraction().GetDefaultValue().GetNumerator() != 50 {
		t.Errorf("expected order mirror 50%%")
	}

	// Unmatched hosts must return 404 rather than silently misrouting traffic
	defaultVH := vhByName["shadowcast_unmatched_vh"]
	if defaultVH == nil || defaultVH.Routes[0].GetDirectResponse().GetStatus() != 404 {
		t.Errorf("expected unmatched virtual host returning 404, got %+v", defaultVH)
	}
}

func TestBuildMultiPolicySnapshot_SharedSourceAndCrossNamespaceIsolation(t *testing.T) {
	// Two policies sharing sourceService in the same namespace with DIFFERENT targets -> merged
	p1 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "p1", Namespace: "default"},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "api", TargetService: "shadow-v1", MirrorPercentage: 15},
	}
	p2 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "p2", Namespace: "default"},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "api", TargetService: "shadow-v2", MirrorPercentage: 30},
	}
	// Cross-namespace service with same short name "api" -> disambiguated
	p3 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "p3", Namespace: "payments"},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "api", TargetService: "shadow-pay", MirrorPercentage: 10},
	}

	snap, err := BuildMultiPolicySnapshot("v-shared", []*trafficv1alpha1.ShadowPolicy{p1, p2, p3})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	clusters := snap.GetResources(resource.ClusterType)
	for _, want := range []string{"api.default", "api.payments", "shadow-v1", "shadow-v2", "shadow-pay"} {
		if _, ok := clusters[want]; !ok {
			t.Errorf("expected cluster %q, got keys %v", want, clusters)
		}
	}

	rc := inlineRouteConfig(t, snap)
	for _, vh := range rc.VirtualHosts {
		seenNames := make(map[string]bool)
		for _, r := range vh.Routes {
			if seenNames[r.Name] {
				t.Errorf("duplicate route name %q in vhost %q", r.Name, vh.Name)
			}
			seenNames[r.Name] = true
		}
		if vh.Name == "shadowcast_vh_api.default" {
			mirrors := vh.Routes[0].GetRoute().GetRequestMirrorPolicies()
			if len(mirrors) != 2 {
				t.Errorf("expected 2 merged mirror policies on api.default, got %d", len(mirrors))
			}
		}
	}
}

func TestPartitionValidAndConflictingPolicies(t *testing.T) {
	valid1 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "a-policy", Namespace: "default"},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "pay", TargetService: "pay-shadow", MirrorPercentage: 20},
	}
	conflict := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "b-conflict", Namespace: "default"},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "pay", TargetService: "pay-shadow", MirrorPercentage: 40},
	}
	invalid := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "c-invalid", Namespace: "default"},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "", TargetService: "x", MirrorPercentage: 150},
	}
	differentTarget := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "d-other-target", Namespace: "default"},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "pay", TargetService: "pay-shadow-v2", MirrorPercentage: 10},
	}

	accepted, invalidMap, conflictMap := PartitionValidAndConflictingPolicies(
		[]*trafficv1alpha1.ShadowPolicy{conflict, invalid, differentTarget, valid1},
	)
	if len(accepted) != 2 {
		t.Fatalf("expected 2 accepted policies (a-policy, d-other-target), got %d", len(accepted))
	}
	if _, ok := invalidMap["default/c-invalid"]; !ok {
		t.Errorf("expected c-invalid flagged in invalidMap")
	}
	if _, ok := conflictMap["default/b-conflict"]; !ok {
		t.Errorf("expected b-conflict flagged in conflictMap")
	}

	// Header-matched duplicates with identical normalized header signature must conflict
	hdr1 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "h1", Namespace: "default"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService: "pay", TargetService: "pay-shadow", MirrorPercentage: 10,
			Headers: []trafficv1alpha1.HeaderMatch{{Name: "X-Canary", Exact: "true"}, {Name: "X-Env", Value: "prod"}},
		},
	}
	hdrDup := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "h2-dup", Namespace: "default"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService: "pay", TargetService: "pay-shadow", MirrorPercentage: 50,
			Headers: []trafficv1alpha1.HeaderMatch{{Name: "x-env", Value: "prod"}, {Name: "x-canary", Exact: "true"}},
		},
	}
	hdrDiff := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "h3-diff", Namespace: "default"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService: "pay", TargetService: "pay-shadow", MirrorPercentage: 30,
			Headers: []trafficv1alpha1.HeaderMatch{{Name: "X-Canary", Exact: "beta"}},
		},
	}
	hdrAccepted, _, hdrConflicts := PartitionValidAndConflictingPolicies([]*trafficv1alpha1.ShadowPolicy{hdr1, hdrDup, hdrDiff})
	if len(hdrAccepted) != 2 {
		t.Fatalf("expected 2 accepted header policies (h1, h3-diff), got %d", len(hdrAccepted))
	}
	if _, ok := hdrConflicts["default/h2-dup"]; !ok {
		t.Errorf("expected h2-dup flagged in hdrConflicts")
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
		rc := inlineRouteConfig(t, snap)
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
		_ = json.NewEncoder(w).Encode(payload)
	}))
	defer srv.Close()

	if _, err := VerifyEnvoyConfig(context.Background(), srv.URL, []ExpectedMirrorRule{
		{SourceCluster: "order-service", TargetCluster: "shadow-service", MirrorPercentage: 25},
	}); err != nil {
		t.Fatalf("expected Envoy verification to succeed, got %v", err)
	}
	if _, err := VerifyEnvoyConfig(context.Background(), srv.URL, []ExpectedMirrorRule{
		{SourceCluster: "order-service", TargetCluster: "shadow-service", MirrorPercentage: 50},
	}); err == nil {
		t.Errorf("expected mismatch error when expecting 50%% but Envoy has 25%%")
	}

	// Verify exact version and stale/deleted cluster rejection
	if _, err := VerifyEnvoyRuntimeState(context.Background(), srv.URL, ExpectedRuntimeState{
		Rules:           []ExpectedMirrorRule{{SourceCluster: "order-service", TargetCluster: "shadow-service", MirrorPercentage: 25}},
		ExpectedVersion: "v-abc",
	}); err != nil {
		t.Fatalf("expected VerifyEnvoyRuntimeState to match v-abc, got %v", err)
	}
	if _, err := VerifyEnvoyRuntimeState(context.Background(), srv.URL, ExpectedRuntimeState{
		Rules:           []ExpectedMirrorRule{{SourceCluster: "order-service", TargetCluster: "shadow-service", MirrorPercentage: 25}},
		ExpectedVersion: "v-newer",
	}); err == nil {
		t.Errorf("expected version mismatch error for v-newer vs v-abc")
	}
	if _, err := VerifyEnvoyRuntimeState(context.Background(), srv.URL, ExpectedRuntimeState{
		DisallowedClusters: []string{"shadow-service"},
	}); err == nil {
		t.Errorf("expected stale cluster error when shadow-service is still present")
	}
}

func TestConnectionTracker_AckAndNackPerNodeAndType(t *testing.T) {
	tr := NewConnectionTracker()
	_ = tr.OnStreamOpen(context.Background(), 1, resource.ClusterType)
	tr.RecordPublishedVersion("envoy-a", "v-2")
	tr.RecordPublishedVersion("envoy-b", "v-2")

	// Stale ACK for v-1 arriving after v-2 was published MUST NOT mark envoy-a synced
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "envoy-a"},
		TypeUrl:     resource.ClusterType,
		VersionInfo: "v-1",
	})
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "envoy-a"},
		TypeUrl:     resource.ListenerType,
		VersionInfo: "v-1",
	})
	if tr.HasAckedVersion("envoy-a", "v-1") || tr.HasAckedVersion("envoy-a", "v-2") {
		t.Fatalf("stale v-1 ACK must not mark envoy-a synced")
	}
	stA, _ := tr.NodeStatus("envoy-a")
	if stA.Resources[resource.ClusterType].LastGoodVersion != "v-1" {
		t.Fatalf("expected LastGoodVersion=v-1 preserved, got %+v", stA.Resources[resource.ClusterType])
	}

	// Valid CDS+LDS ACK for v-2 marks envoy-a synced while envoy-b stays pending (isolated per node)
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "envoy-a"},
		TypeUrl:     resource.ClusterType,
		VersionInfo: "v-2",
	})
	if tr.HasAckedVersion("envoy-a", "v-2") {
		t.Fatalf("must not report ACKed before ListenerType is also ACKed")
	}
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "envoy-a"},
		TypeUrl:     resource.ListenerType,
		VersionInfo: "v-2",
	})
	if !tr.HasAckedVersion("envoy-a", "v-2") {
		t.Fatalf("expected HasAckedVersion=true for envoy-a after CDS+LDS ACK")
	}
	if tr.HasAckedVersion("envoy-b", "v-2") {
		t.Fatalf("envoy-b must remain unsynced independently of envoy-a")
	}

	// NACK on LDS must NOT be wiped by a subsequent ACK on CDS!
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "envoy-a"},
		TypeUrl:     resource.ListenerType,
		VersionInfo: "v-2",
		ErrorDetail: &status.Status{Message: "bad listener"},
	})
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "envoy-a"},
		TypeUrl:     resource.ClusterType,
		VersionInfo: "v-2",
	})
	if tr.HasAckedVersion("envoy-a", "v-2") {
		t.Fatalf("unrelated CDS ACK must NOT clear LDS NACK")
	}
	if nack := tr.LastNackForNode("envoy-a"); nack == "" {
		t.Fatalf("expected LDS NACK still visible after unrelated CDS ACK")
	}

	// Subsequent clean LDS ACK clears the LDS NACK and preserves LastGoodVersion
	_ = tr.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{
		Node:        &core.Node{Id: "envoy-a"},
		TypeUrl:     resource.ListenerType,
		VersionInfo: "v-2",
	})
	if !tr.HasAckedVersion("envoy-a", "v-2") || tr.LastNackForNode("envoy-a") != "" {
		t.Fatalf("expected LDS ACK to clear NACK and restore synced state")
	}

	tr.OnStreamClosed(1, &core.Node{Id: "envoy-a"})
	if tr.HasAckedVersion("envoy-a", "v-2") {
		t.Fatalf("disconnected envoy-a must not report HasAckedVersion=true")
	}
	stA, _ = tr.NodeStatus("envoy-a")
	if stA.Connected || tr.HasActiveStream() {
		t.Fatalf("expected envoy-a disconnected after stream close")
	}
}

func TestMakeHTTPListenerAndRouteConfig(t *testing.T) {
	policy := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "test-listener-policy", Namespace: "test-ns"},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "test-source-svc",
			TargetService:    "test-target-svc",
			MirrorPercentage: 50,
		},
	}
	routeCfg := makeRouteConfig("local_route", policy)
	l, err := makeHTTPListener("ingress_listener", 10000, routeCfg)
	if err != nil || l.Name != "ingress_listener" {
		t.Fatalf("makeHTTPListener failed: %v", err)
	}
}

func TestBuildMultiPolicySnapshot_SharedTargetDisambiguatesClustersAndSessionHeader(t *testing.T) {
	polA := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "pol-a",
			Namespace:   "default",
			Annotations: map[string]string{SessionIDAnnotation: "sess-a"},
		},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "svc-a",
			TargetService:    "shared-shadow",
			MirrorPercentage: 30,
		},
	}
	polB := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "pol-b",
			Namespace:   "default",
			Annotations: map[string]string{SessionIDAnnotation: "sess-b"},
		},
		Spec: trafficv1alpha1.ShadowPolicySpec{
			SourceService:    "svc-b",
			TargetService:    "shared-shadow",
			MirrorPercentage: 40,
		},
	}

	resolved := ResolvePolicyClusters([]*trafficv1alpha1.ShadowPolicy{polA, polB})
	wantTgtA := "shared-shadow--default-pol-a"
	wantTgtB := "shared-shadow--default-pol-b"
	if resolved["default/pol-a"].TargetCluster != wantTgtA {
		t.Fatalf("expected pol-a target cluster %q, got %q", wantTgtA, resolved["default/pol-a"].TargetCluster)
	}
	if resolved["default/pol-b"].TargetCluster != wantTgtB {
		t.Fatalf("expected pol-b target cluster %q, got %q", wantTgtB, resolved["default/pol-b"].TargetCluster)
	}

	snap, err := BuildMultiPolicySnapshot("v-shared-tgt", []*trafficv1alpha1.ShadowPolicy{polA, polB})
	if err != nil {
		t.Fatalf("unexpected snapshot build error: %v", err)
	}
	clusters := snap.GetResources(resource.ClusterType)
	for _, want := range []string{"svc-a", "svc-b", wantTgtA, wantTgtB} {
		cRes, ok := clusters[want]
		if !ok {
			t.Fatalf("missing cluster %q in snapshot", want)
		}
		if want == wantTgtA || want == wantTgtB {
			cl := cRes.(*cluster.Cluster)
			addr := cl.LoadAssignment.Endpoints[0].LbEndpoints[0].HostIdentifier.(*endpoint.LbEndpoint_Endpoint).Endpoint.Address.Address.(*core.Address_SocketAddress).SocketAddress
			if addr.Address != "shared-shadow.default.svc.cluster.local" {
				t.Errorf("cluster %q should still resolve to shared-shadow.default.svc.cluster.local, got %q", want, addr.Address)
			}
		}
	}

	rc := inlineRouteConfig(t, snap)
	foundHeader := map[string]string{}
	for _, vh := range rc.VirtualHosts {
		for _, rt := range vh.Routes {
			for _, h := range rt.RequestHeadersToAdd {
				if h.GetHeader().GetKey() == "X-Shadow-Session-ID" {
					foundHeader[rt.GetRoute().GetCluster()] = h.GetHeader().GetValue()
				}
			}
		}
	}
	if foundHeader["svc-a"] != "sess-a" || foundHeader["svc-b"] != "sess-b" {
		t.Fatalf("expected independent X-Shadow-Session-ID headers per route, got %+v", foundHeader)
	}

	// Merged catch-all routes (same source, different targets) must NOT stamp one session's ID onto both.
	m1 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "m1", Namespace: "default", Annotations: map[string]string{SessionIDAnnotation: "s1"}},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "shared-src", TargetService: "tgt-1", MirrorPercentage: 10},
	}
	m2 := &trafficv1alpha1.ShadowPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "m2", Namespace: "default", Annotations: map[string]string{SessionIDAnnotation: "s2"}},
		Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "shared-src", TargetService: "tgt-2", MirrorPercentage: 20},
	}
	mergedSnap, err := BuildMultiPolicySnapshot("v-merged", []*trafficv1alpha1.ShadowPolicy{m1, m2})
	if err != nil {
		t.Fatalf("unexpected merged snapshot error: %v", err)
	}
	mrc := inlineRouteConfig(t, mergedSnap)
	for _, rt := range mrc.VirtualHosts[0].Routes {
		if len(rt.RequestHeadersToAdd) != 0 {
			t.Fatalf("merged catch-all route %q must not stamp single X-Shadow-Session-ID, got %+v", rt.Name, rt.RequestHeadersToAdd)
		}
	}
}

func TestConnectionTracker_ConcurrentStress(t *testing.T) {
	tr := NewConnectionTracker()
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			nodeID := "envoy-node"
			if id%2 == 0 {
				nodeID = "envoy-node-a"
			}
			streamID := int64(id + 1)
			_ = tr.OnStreamOpen(context.Background(), streamID, resource.ClusterType)
			for step := 0; step < 50; step++ {
				ver := "v-1"
				if step%2 == 0 {
					ver = "v-2"
				}
				tr.RecordPublishedVersion(nodeID, ver)
				_ = tr.OnStreamRequest(streamID, &discoverygrpc.DiscoveryRequest{
					Node:        &core.Node{Id: nodeID},
					TypeUrl:     resource.ClusterType,
					VersionInfo: ver,
				})
				if step%5 == 0 {
					_ = tr.OnStreamRequest(streamID, &discoverygrpc.DiscoveryRequest{
						Node:        &core.Node{Id: nodeID},
						TypeUrl:     resource.ListenerType,
						VersionInfo: ver,
						ErrorDetail: &status.Status{Message: "transient nack"},
					})
				} else {
					_ = tr.OnStreamRequest(streamID, &discoverygrpc.DiscoveryRequest{
						Node:        &core.Node{Id: nodeID},
						TypeUrl:     resource.ListenerType,
						VersionInfo: ver,
					})
				}
				_ = tr.Snapshot()
				_ = tr.HasAckedVersion(nodeID, ver)
				_ = tr.LastNackForNode(nodeID)
			}
			tr.OnStreamClosed(streamID, &core.Node{Id: nodeID})
		}(i)
	}
	wg.Wait()
	if tr.HasActiveStream() {
		t.Fatalf("expected 0 active streams after stress test")
	}
}
