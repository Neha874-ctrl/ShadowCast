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

// DefaultSnapshotOptions reads snapshot defaults from environment variables
// while preserving backward-compatible defaults (port 10000, k8s DNS mode).
func DefaultSnapshotOptions() SnapshotOptions {
	opts := SnapshotOptions{
		UpstreamMode:          os.Getenv("UPSTREAM_MODE"),
		HostGatewayIP:         os.Getenv("HOST_GATEWAY_IP"),
		ListenerPort:          DefaultListenerPort,
		DefaultPrimaryService: "order-service",
		DefaultNamespace:      "default",
		PrimaryPort:           8080,
		TargetPort:            8080,
	}
	if p := os.Getenv("ENVOY_LISTENER_PORT"); p != "" {
		if parsed, err := strconv.ParseUint(p, 10, 32); err == nil && parsed > 0 && parsed <= 65535 {
			opts.ListenerPort = uint32(parsed)
		}
	}
	if svc := os.Getenv("DEFAULT_PRIMARY_SERVICE"); svc != "" {
		opts.DefaultPrimaryService = svc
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
		fmt.Fprintf(h, "p=%s/%s;rv=%s;src=%s;tgt=%s;pct=%d;strip=%t;",
			p.Namespace, p.Name, p.ResourceVersion,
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

	clusterMap := make(map[string]*cluster.Cluster)
	validPolicies := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policies))

	for _, policy := range policies {
		if err := ValidatePolicy(policy); err != nil {
			return nil, fmt.Errorf("invalid policy %s/%s: %w", policy.Namespace, policy.Name, err)
		}
		validPolicies = append(validPolicies, policy)

		if _, exists := clusterMap[policy.Spec.SourceService]; !exists {
			host, port, disc := resolveEndpoint(policy.Spec.SourceService, policy.Namespace, false, opts)
			clusterMap[policy.Spec.SourceService] = makeCluster(policy.Spec.SourceService, host, port, disc)
		}
		if policy.Spec.MirrorPercentage > 0 {
			if _, exists := clusterMap[policy.Spec.TargetService]; !exists {
				host, port, disc := resolveEndpoint(policy.Spec.TargetService, policy.Namespace, true, opts)
				clusterMap[policy.Spec.TargetService] = makeCluster(policy.Spec.TargetService, host, port, disc)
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

	routeConfig := makeMultiPolicyRouteConfig(DefaultRouteConfigName, validPolicies)
	listener, err := makeHTTPListener(DefaultIngressName, opts.ListenerPort, routeConfig)
	if err != nil {
		return nil, fmt.Errorf("failed to create listener: %w", err)
	}

	snapshot, err := cachev3.NewSnapshot(
		version,
		map[resource.Type][]types.Resource{
			resource.EndpointType: {},
			resource.ClusterType:  clusters,
			resource.RouteType:    {routeConfig},
			resource.ListenerType: {listener},
		},
	)
	if err != nil {
		return nil, fmt.Errorf("failed to create snapshot: %w", err)
	}

	return snapshot, nil
}

// BuildFallbackSnapshot creates the primary-only xDS snapshot when no active ShadowPolicies exist.
func BuildFallbackSnapshot(version string) (cachev3.ResourceSnapshot, error) {
	return BuildFallbackSnapshotWithOptions(version, DefaultSnapshotOptions())
}

// BuildFallbackSnapshotWithOptions creates a primary-only fallback snapshot with explicit options.
func BuildFallbackSnapshotWithOptions(version string, opts SnapshotOptions) (cachev3.ResourceSnapshot, error) {
	if opts.ListenerPort == 0 {
		opts.ListenerPort = DefaultListenerPort
	}
	if opts.DefaultPrimaryService == "" {
		opts.DefaultPrimaryService = "order-service"
	}
	if opts.DefaultNamespace == "" {
		opts.DefaultNamespace = "default"
	}

	sourceHost, port, discoveryType := resolveEndpoint(opts.DefaultPrimaryService, opts.DefaultNamespace, false, opts)
	primaryCluster := makeCluster(opts.DefaultPrimaryService, sourceHost, port, discoveryType)
	routeConfig := makePrimaryOnlyRouteConfig(DefaultRouteConfigName, opts.DefaultPrimaryService)

	listener, err := makeHTTPListener(DefaultIngressName, opts.ListenerPort, routeConfig)
	if err != nil {
		return nil, fmt.Errorf("failed to create fallback listener: %w", err)
	}

	snapshot, err := cachev3.NewSnapshot(
		version,
		map[resource.Type][]types.Resource{
			resource.EndpointType: {},
			resource.ClusterType:  {primaryCluster},
			resource.RouteType:    {routeConfig},
			resource.ListenerType: {listener},
		},
	)
	if err != nil {
		return nil, fmt.Errorf("failed to create fallback snapshot: %w", err)
	}

	return snapshot, nil
}
