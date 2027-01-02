package xds

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"

	cluster "github.com/envoyproxy/go-control-plane/envoy/config/cluster/v3"
	listenerv3 "github.com/envoyproxy/go-control-plane/envoy/config/listener/v3"
	routev3 "github.com/envoyproxy/go-control-plane/envoy/config/route/v3"
	hcmv3 "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/network/http_connection_manager/v3"
	types "github.com/envoyproxy/go-control-plane/pkg/cache/types"
	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resource "github.com/envoyproxy/go-control-plane/pkg/resource/v3"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
)

// SnapshotOptions configures Envoy xDS snapshot generation.
type SnapshotOptions struct {
	UpstreamMode          string
	HostGatewayIP         string
	ListenerPort          uint32
	DefaultPrimaryService string
	DefaultNamespace      string
	PrimaryPort           uint32
	TargetPort            uint32
}

// resolvedPolicy pairs a policy with its collision-free Envoy cluster names.
type resolvedPolicy struct {
	policy        *trafficv1alpha1.ShadowPolicy
	sourceCluster string
	targetCluster string
}

// DefaultSnapshotOptions reads snapshot defaults from environment variables.
// DefaultPrimaryService intentionally defaults to empty so empty policy sets produce
// a safe baseline snapshot without referencing nonexistent hardcoded services.
func DefaultSnapshotOptions() SnapshotOptions {
	opts := SnapshotOptions{
		UpstreamMode:          os.Getenv("UPSTREAM_MODE"),
		HostGatewayIP:         os.Getenv("HOST_GATEWAY_IP"),
		ListenerPort:          DefaultListenerPort,
		DefaultPrimaryService: os.Getenv("DEFAULT_PRIMARY_SERVICE"),
		DefaultNamespace:      "default",
		PrimaryPort:           8080,
		TargetPort:            8080,
	}
	if p := os.Getenv("ENVOY_LISTENER_PORT"); p != "" {
		if parsed, err := strconv.ParseUint(p, 10, 32); err == nil && parsed > 0 && parsed <= 65535 {
			opts.ListenerPort = uint32(parsed)
		}
	}
	if ns := os.Getenv("DEFAULT_NAMESPACE"); ns != "" {
		opts.DefaultNamespace = ns
	}
	if opts.UpstreamMode == "host" {
		opts.PrimaryPort = 8081
		opts.TargetPort = 8082
	}
	return opts
}

// ValidatePolicy verifies that a ShadowPolicy spec can safely be converted to Envoy xDS config.
func ValidatePolicy(policy *trafficv1alpha1.ShadowPolicy) error {
	if policy == nil {
		return errors.New("policy cannot be nil")
	}
	src := strings.TrimSpace(policy.Spec.SourceService)
	tgt := strings.TrimSpace(policy.Spec.TargetService)
	if src == "" {
		return errors.New("sourceService must not be empty")
	}
	if tgt == "" {
		return errors.New("targetService must not be empty")
	}
	if strings.ContainsAny(src, " /:?#") || strings.ContainsAny(tgt, " /:?#") {
		return errors.New("sourceService and targetService must be valid service names without URL schemes or paths")
	}
	if policy.Spec.MirrorPercentage < 0 || policy.Spec.MirrorPercentage > 100 {
		return fmt.Errorf("mirrorPercentage must be between 0 and 100, got %d", policy.Spec.MirrorPercentage)
	}
	for i, h := range policy.Spec.Headers {
		if strings.TrimSpace(h.Name) == "" {
			return fmt.Errorf("headers[%d].name must not be empty", i)
		}
	}
	return nil
}

// PartitionValidAndConflictingPolicies validates all policies deterministically and separates
// active non-conflicting policies from invalid or duplicate/conflicting catch-all policies.
// Conflicts are keyed by "<namespace>/<name>" -> human-readable error message.
func PartitionValidAndConflictingPolicies(policies []*trafficv1alpha1.ShadowPolicy) (
	accepted []*trafficv1alpha1.ShadowPolicy,
	invalid map[string]error,
	conflicts map[string]error,
) {
	invalid = make(map[string]error)
	conflicts = make(map[string]error)

	sorted := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policies))
	for _, p := range policies {
		if p == nil || !p.DeletionTimestamp.IsZero() {
			continue
		}
		sorted = append(sorted, p)
	}
	// Sort by CreationTimestamp ascending (oldest existing policy wins conflicts),
	// then deterministically tie-break by namespace/name when timestamps are equal.
	sort.Slice(sorted, func(i, j int) bool {
		ti := sorted[i].CreationTimestamp.Time
		tj := sorted[j].CreationTimestamp.Time
		if !ti.Equal(tj) {
			if ti.IsZero() {
				return false
			}
			if tj.IsZero() {
				return true
			}
			return ti.Before(tj)
		}
		return sorted[i].Namespace+"/"+sorted[i].Name < sorted[j].Namespace+"/"+sorted[j].Name
	})

	// Detect duplicate policies sharing (namespace, sourceService, targetService, normalizedHeaders).
	// Policies with the same source and DIFFERENT targets remain valid and are aggregated on the route.
	// Header-matched policies with identical header signatures for the same source/target conflict.
	type policySigKey struct {
		namespace string
		source    string
		target    string
		headers   string
	}
	seenPolicies := make(map[policySigKey]string)

	for _, p := range sorted {
		key := p.Namespace + "/" + p.Name
		if err := ValidatePolicy(p); err != nil {
			invalid[key] = err
			continue
		}
		pk := policySigKey{
			namespace: p.Namespace,
			source:    p.Spec.SourceService,
			target:    p.Spec.TargetService,
			headers:   normalizedHeaderSignature(p.Spec.Headers),
		}
		if owner, exists := seenPolicies[pk]; exists {
			scope := "catch-all"
			if pk.headers != "" {
				scope = fmt.Sprintf("headers[%s]", pk.headers)
			}
			conflicts[key] = fmt.Errorf(
				"conflicts with existing policy %s for %s -> %s (%s) in namespace %s",
				owner, p.Spec.SourceService, p.Spec.TargetService, scope, p.Namespace,
			)
			continue
		}
		seenPolicies[pk] = key
		accepted = append(accepted, p)
	}
	return accepted, invalid, conflicts
}

func normalizedHeaderSignature(headers []trafficv1alpha1.HeaderMatch) string {
	if len(headers) == 0 {
		return ""
	}
	parts := make([]string, 0, len(headers))
	for _, h := range headers {
		val := h.Value
		if h.Exact != "" {
			val = h.Exact
		}
		parts = append(parts, strings.ToLower(strings.TrimSpace(h.Name))+"="+val)
	}
	sort.Strings(parts)
	return strings.Join(parts, "&")
}

// PolicyClusterNames holds the collision-free Envoy cluster names and route-merge
// attribution metadata assigned to a ShadowPolicy.
type PolicyClusterNames struct {
	SourceCluster       string
	TargetCluster       string
	MergedCatchAllRoute bool
}

// ResolvePolicyClusters returns the exact Envoy source and target cluster names assigned
// to each policy, keyed by "<namespace>/<name>". This is the single source of truth shared
// by snapshot generation, ShadowPolicy.status, and Prometheus/Envoy mirror-counter association.
func ResolvePolicyClusters(policies []*trafficv1alpha1.ShadowPolicy) map[string]PolicyClusterNames {
	resolved := resolvePolicyClusters(policies)
	catchAllCountBySource := make(map[string]int)
	for _, rp := range resolved {
		if rp.policy != nil && len(rp.policy.Spec.Headers) == 0 {
			catchAllCountBySource[rp.sourceCluster]++
		}
	}
	out := make(map[string]PolicyClusterNames, len(resolved))
	for _, rp := range resolved {
		key := rp.policy.Namespace + "/" + rp.policy.Name
		isMerged := len(rp.policy.Spec.Headers) == 0 && catchAllCountBySource[rp.sourceCluster] > 1
		out[key] = PolicyClusterNames{
			SourceCluster:       rp.sourceCluster,
			TargetCluster:       rp.targetCluster,
			MergedCatchAllRoute: isMerged,
		}
	}
	return out
}

// resolvePolicyClusters keeps short Envoy cluster names when unique (preserving
// Prometheus/Grafana labels for single-policy deployments) and qualifies colliding names:
//   - cross-namespace source/target collisions: "<service>.<namespace>"
//   - multiple active policies sharing the same targetService: "<target>--<ns>-<name>"
//     so Envoy emits independent per-policy upstream request/error counters even when
//     multiple policies mirror to the same underlying Kubernetes Service.
func resolvePolicyClusters(policies []*trafficv1alpha1.ShadowPolicy) []resolvedPolicy {
	nsBySvc := make(map[string]map[string]bool)
	targetUsers := make(map[string]int)
	record := func(svc, ns string) {
		if _, ok := nsBySvc[svc]; !ok {
			nsBySvc[svc] = make(map[string]bool)
		}
		nsBySvc[svc][ns] = true
	}
	for _, p := range policies {
		record(p.Spec.SourceService, p.Namespace)
		if p.Spec.MirrorPercentage > 0 {
			record(p.Spec.TargetService, p.Namespace)
			targetUsers[p.Namespace+"/"+p.Spec.TargetService]++
		}
	}

	sourceClusterName := func(svc, ns string) string {
		if len(nsBySvc[svc]) > 1 && ns != "" {
			return fmt.Sprintf("%s.%s", svc, ns)
		}
		return svc
	}

	targetClusterName := func(p *trafficv1alpha1.ShadowPolicy) string {
		base := sourceClusterName(p.Spec.TargetService, p.Namespace)
		if p.Spec.MirrorPercentage > 0 && targetUsers[p.Namespace+"/"+p.Spec.TargetService] > 1 {
			ns := p.Namespace
			if ns == "" {
				ns = "default"
			}
			return fmt.Sprintf("%s--%s-%s", base, ns, p.Name)
		}
		return base
	}

	out := make([]resolvedPolicy, 0, len(policies))
	for _, p := range policies {
		out = append(out, resolvedPolicy{
			policy:        p,
			sourceCluster: sourceClusterName(p.Spec.SourceService, p.Namespace),
			targetCluster: targetClusterName(p),
		})
	}
	return out
}

// ComputeSnapshotVersion returns a deterministic version hash across all active policies
// so identical policy sets avoid redundant xDS churn while any spec change bumps the version.
func ComputeSnapshotVersion(policies []*trafficv1alpha1.ShadowPolicy, opts SnapshotOptions) string {
	sorted := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policies))
	for _, p := range policies {
		if p != nil {
			sorted = append(sorted, p)
		}
	}
	sort.Slice(sorted, func(i, j int) bool {
		return sorted[i].Namespace+"/"+sorted[i].Name < sorted[j].Namespace+"/"+sorted[j].Name
	})

	h := sha256.New()
	fmt.Fprintf(h, "mode=%s;gw=%s;port=%d;default=%s/%s;",
		opts.UpstreamMode, opts.HostGatewayIP, opts.ListenerPort,
		opts.DefaultNamespace, opts.DefaultPrimaryService)
	for _, p := range sorted {
		// Hash semantic desired state (Generation + spec + strip-auth annotation),
		// NOT ResourceVersion, because status updates bump ResourceVersion in Kubernetes
		// and must NEVER trigger spurious xDS snapshot churn or invalidate Envoy ACKs.
		fmt.Fprintf(h, "p=%s/%s;gen=%d;src=%s;tgt=%s;pct=%d;strip=%t;",
			p.Namespace, p.Name, p.Generation,
			p.Spec.SourceService, p.Spec.TargetService, p.Spec.MirrorPercentage,
			shouldStripAuth(p))
		for _, hdr := range p.Spec.Headers {
			fmt.Fprintf(h, "h=%s:%s:%s;", hdr.Name, hdr.Value, hdr.Exact)
		}
		for _, f := range p.Spec.IgnoredFields {
			fmt.Fprintf(h, "i=%s;", f)
		}
	}
	return "v-" + hex.EncodeToString(h.Sum(nil))[:16]
}

func resolveEndpoint(serviceName, namespace string, isTarget bool, opts SnapshotOptions) (string, uint32, cluster.Cluster_DiscoveryType) {
	if opts.UpstreamMode == "host" {
		port := opts.PrimaryPort
		if isTarget {
			port = opts.TargetPort
		}
		return opts.HostGatewayIP, port, cluster.Cluster_STATIC
	}
	ns := namespace
	if ns == "" {
		ns = opts.DefaultNamespace
	}
	port := opts.PrimaryPort
	if isTarget {
		port = opts.TargetPort
	}
	if port == 0 {
		port = 8080
	}
	return fmt.Sprintf("%s.%s.svc.cluster.local", serviceName, ns), port, cluster.Cluster_LOGICAL_DNS
}

// BuildSnapshotFromPolicies builds a complete, deterministic xDS snapshot and its version
// from the full set of active Kubernetes ShadowPolicy resources.
func BuildSnapshotFromPolicies(policies []trafficv1alpha1.ShadowPolicy, opts ...SnapshotOptions) (cachev3.ResourceSnapshot, string, error) {
	so := DefaultSnapshotOptions()
	if len(opts) > 0 {
		so = opts[0]
	}
	ptrs := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policies))
	for i := range policies {
		ptrs = append(ptrs, &policies[i])
	}
	version := ComputeSnapshotVersion(ptrs, so)
	snap, err := BuildMultiPolicySnapshotWithOptions(version, ptrs, so)
	if err != nil {
		return nil, "", err
	}
	return snap, version, nil
}

// BuildSnapshot creates an xDS snapshot for a single ShadowPolicy (kept for compatibility).
func BuildSnapshot(version string, policy *trafficv1alpha1.ShadowPolicy) (cachev3.ResourceSnapshot, error) {
	return BuildMultiPolicySnapshotWithOptions(version, []*trafficv1alpha1.ShadowPolicy{policy}, DefaultSnapshotOptions())
}

// BuildMultiPolicySnapshot creates a combined xDS snapshot for all active ShadowPolicies.
func BuildMultiPolicySnapshot(version string, policies []*trafficv1alpha1.ShadowPolicy) (cachev3.ResourceSnapshot, error) {
	return BuildMultiPolicySnapshotWithOptions(version, policies, DefaultSnapshotOptions())
}

// BuildMultiPolicySnapshotWithOptions builds a consistent multi-policy snapshot using explicit options.
func BuildMultiPolicySnapshotWithOptions(version string, policies []*trafficv1alpha1.ShadowPolicy, opts SnapshotOptions) (cachev3.ResourceSnapshot, error) {
	if len(policies) == 0 {
		return BuildFallbackSnapshotWithOptions(version, opts)
	}

	if opts.ListenerPort == 0 {
		opts.ListenerPort = DefaultListenerPort
	}

	validPolicies := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policies))
	for _, policy := range policies {
		if err := ValidatePolicy(policy); err != nil {
			return nil, fmt.Errorf("invalid policy %s/%s: %w", policy.Namespace, policy.Name, err)
		}
		validPolicies = append(validPolicies, policy)
	}

	resolved := resolvePolicyClusters(validPolicies)
	clusterMap := make(map[string]*cluster.Cluster)
	for _, rp := range resolved {
		if _, exists := clusterMap[rp.sourceCluster]; !exists {
			host, port, disc := resolveEndpoint(rp.policy.Spec.SourceService, rp.policy.Namespace, false, opts)
			clusterMap[rp.sourceCluster] = makeCluster(rp.sourceCluster, host, port, disc)
		}
		if rp.policy.Spec.MirrorPercentage > 0 {
			if _, exists := clusterMap[rp.targetCluster]; !exists {
				host, port, disc := resolveEndpoint(rp.policy.Spec.TargetService, rp.policy.Namespace, true, opts)
				clusterMap[rp.targetCluster] = makeCluster(rp.targetCluster, host, port, disc)
			}
		}
	}

	clusterNames := make([]string, 0, len(clusterMap))
	for name := range clusterMap {
		clusterNames = append(clusterNames, name)
	}
	sort.Strings(clusterNames)

	clusters := make([]types.Resource, 0, len(clusterNames))
	for _, name := range clusterNames {
		clusters = append(clusters, clusterMap[name])
	}

	routeConfig := makeMultiPolicyRouteConfig(DefaultRouteConfigName, resolved)
	listener, err := makeHTTPListener(DefaultIngressName, opts.ListenerPort, routeConfig)
	if err != nil {
		return nil, fmt.Errorf("failed to create listener: %w", err)
	}

	snapshot, err := cachev3.NewSnapshot(
		version,
		map[resource.Type][]types.Resource{
			resource.EndpointType: {},
			resource.ClusterType:  clusters,
			resource.RouteType:    {},
			resource.ListenerType: {listener},
		},
	)
	if err != nil {
		return nil, fmt.Errorf("failed to create snapshot: %w", err)
	}
	if err := snapshot.Consistent(); err != nil {
		return nil, fmt.Errorf("generated multi-policy snapshot failed consistency check: %w", err)
	}
	if err := ValidateSnapshot(snapshot); err != nil {
		return nil, fmt.Errorf("generated multi-policy snapshot failed validation: %w", err)
	}

	return snapshot, nil
}

// BuildFallbackSnapshot creates a valid safe baseline xDS snapshot when no active ShadowPolicies exist.
func BuildFallbackSnapshot(version string) (cachev3.ResourceSnapshot, error) {
	return BuildFallbackSnapshotWithOptions(version, DefaultSnapshotOptions())
}

// BuildFallbackSnapshotWithOptions creates a baseline snapshot with zero hardcoded services
// unless opts.DefaultPrimaryService is explicitly configured.
func BuildFallbackSnapshotWithOptions(version string, opts SnapshotOptions) (cachev3.ResourceSnapshot, error) {
	if opts.ListenerPort == 0 {
		opts.ListenerPort = DefaultListenerPort
	}
	if opts.DefaultNamespace == "" {
		opts.DefaultNamespace = "default"
	}

	var clusters []types.Resource
	routeConfig := makeBaselineRouteConfig(DefaultRouteConfigName)

	// Only attach a default primary cluster when the operator explicitly configured one.
	if strings.TrimSpace(opts.DefaultPrimaryService) != "" {
		sourceHost, port, discoveryType := resolveEndpoint(opts.DefaultPrimaryService, opts.DefaultNamespace, false, opts)
		clusters = append(clusters, makeCluster(opts.DefaultPrimaryService, sourceHost, port, discoveryType))
		routeConfig = makePrimaryOnlyRouteConfig(DefaultRouteConfigName, opts.DefaultPrimaryService)
	} else {
		clusters = []types.Resource{}
	}

	listener, err := makeHTTPListener(DefaultIngressName, opts.ListenerPort, routeConfig)
	if err != nil {
		return nil, fmt.Errorf("failed to create fallback listener: %w", err)
	}

	snapshot, err := cachev3.NewSnapshot(
		version,
		map[resource.Type][]types.Resource{
			resource.EndpointType: {},
			resource.ClusterType:  clusters,
			resource.RouteType:    {},
			resource.ListenerType: {listener},
		},
	)
	if err != nil {
		return nil, fmt.Errorf("failed to create fallback snapshot: %w", err)
	}
	if err := snapshot.Consistent(); err != nil {
		return nil, fmt.Errorf("generated fallback snapshot failed consistency check: %w", err)
	}
	if err := ValidateSnapshot(snapshot); err != nil {
		return nil, fmt.Errorf("generated fallback snapshot failed validation: %w", err)
	}

	return snapshot, nil
}

// ValidateSnapshot verifies structural integrity for ShadowCast's inline-route LDS/CDS snapshots:
// every listener embeds a valid RouteConfiguration, and every route/mirror cluster reference
// resolves to a cluster present in the same snapshot (zero orphaned references).
func ValidateSnapshot(snapshot cachev3.ResourceSnapshot) error {
	if snapshot == nil {
		return errors.New("snapshot cannot be nil")
	}
	clusters := snapshot.GetResources(resource.ClusterType)
	listeners := snapshot.GetResources(resource.ListenerType)
	if len(listeners) == 0 {
		return errors.New("snapshot must contain at least one listener")
	}

	validateRouteCfg := func(rc *routev3.RouteConfiguration) error {
		if rc == nil {
			return errors.New("route configuration is nil")
		}
		for _, vh := range rc.GetVirtualHosts() {
			for _, rt := range vh.GetRoutes() {
				act := rt.GetRoute()
				if act == nil {
					continue
				}
				src := act.GetCluster()
				if src == "" {
					return fmt.Errorf("route %q has empty cluster reference", rt.GetName())
				}
				if _, ok := clusters[src]; !ok {
					return fmt.Errorf("route %q references missing cluster %q", rt.GetName(), src)
				}
				for _, mp := range act.GetRequestMirrorPolicies() {
					tgt := mp.GetCluster()
					if tgt == "" {
						return fmt.Errorf("route %q has mirror policy with empty cluster", rt.GetName())
					}
					if _, ok := clusters[tgt]; !ok {
						return fmt.Errorf("route %q mirror policy references missing cluster %q", rt.GetName(), tgt)
					}
				}
			}
		}
		return nil
	}

	for name, res := range listeners {
		lis, ok := res.(*listenerv3.Listener)
		if !ok {
			return fmt.Errorf("listener %q has unexpected type %T", name, res)
		}
		for _, fc := range lis.GetFilterChains() {
			for _, f := range fc.GetFilters() {
				typed := f.GetTypedConfig()
				if typed == nil {
					continue
				}
				var hcmCfg hcmv3.HttpConnectionManager
				if err := typed.UnmarshalTo(&hcmCfg); err != nil {
					return fmt.Errorf("listener %q filter %q failed to unmarshal HCM: %w", name, f.GetName(), err)
				}
				if rc := hcmCfg.GetRouteConfig(); rc != nil {
					if err := validateRouteCfg(rc); err != nil {
						return err
					}
				}
			}
		}
	}

	for name, res := range snapshot.GetResources(resource.RouteType) {
		rc, ok := res.(*routev3.RouteConfiguration)
		if !ok {
			return fmt.Errorf("route config %q has unexpected type %T", name, res)
		}
		if err := validateRouteCfg(rc); err != nil {
			return err
		}
	}
	return nil
}
