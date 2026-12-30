package xds

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// ExpectedMirrorRule defines a cluster/percentage pair that must exist in Envoy's runtime config_dump.
type ExpectedMirrorRule struct {
	SourceCluster    string
	TargetCluster    string
	MirrorPercentage int32
}

// RuntimeConfigVerification summarizes what Envoy actually applied according to /config_dump.
type RuntimeConfigVerification struct {
	MatchedClusters map[string]bool
	ObservedMirrors map[string]map[string]uint32 // source -> target -> mirror %
	RouteVersion    string
	ClusterVersion  string
}

type configDumpPayload struct {
	Configs []map[string]any `json:"configs"`
}

// ExpectedRuntimeState specifies expected dynamic clusters, mirror rules, and optional
// version/stale-cluster assertions when inspecting Envoy's /config_dump.
type ExpectedRuntimeState struct {
	Rules              []ExpectedMirrorRule
	ExpectedVersion    string
	DisallowedClusters []string
}

// VerifyEnvoyConfig inspects Envoy's /config_dump admin endpoint and verifies that
// dynamic clusters and active request_mirror_policies match the expected rules.
func VerifyEnvoyConfig(ctx context.Context, adminURL string, rules []ExpectedMirrorRule) (*RuntimeConfigVerification, error) {
	return VerifyEnvoyRuntimeState(ctx, adminURL, ExpectedRuntimeState{Rules: rules})
}

// VerifyEnvoyRuntimeState inspects Envoy's /config_dump and verifies mirror rules,
// optional exact snapshot version, and absence of deleted/stale dynamic clusters.
func VerifyEnvoyRuntimeState(ctx context.Context, adminURL string, expected ExpectedRuntimeState) (*RuntimeConfigVerification, error) {
	endpointURL := strings.TrimRight(adminURL, "/") + "/config_dump?include_eds=false"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpointURL, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to build Envoy config_dump request: %w", err)
	}

	client := &http.Client{Timeout: 3 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("failed to fetch Envoy config_dump: %w", err)
	}
	defer func() {
		_ = resp.Body.Close()
	}()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("Envoy config_dump returned unexpected status %d", resp.StatusCode)
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, fmt.Errorf("failed to read Envoy config_dump body: %w", err)
	}

	res, err := ParseAndVerifyConfigDump(body, expected.Rules)
	if err != nil {
		return res, err
	}
	if expected.ExpectedVersion != "" {
		if res.ClusterVersion != expected.ExpectedVersion {
			return res, fmt.Errorf("Envoy cluster version %q does not match expected %q", res.ClusterVersion, expected.ExpectedVersion)
		}
		if res.RouteVersion != expected.ExpectedVersion {
			return res, fmt.Errorf("Envoy listener/route version %q does not match expected %q", res.RouteVersion, expected.ExpectedVersion)
		}
	}
	for _, stale := range expected.DisallowedClusters {
		if res.MatchedClusters[stale] {
			return res, fmt.Errorf("deleted/stale cluster %q is still active in Envoy config_dump", stale)
		}
	}
	return res, nil
}

// ParseAndVerifyConfigDump validates an Envoy /config_dump JSON payload against expected mirror rules.
func ParseAndVerifyConfigDump(raw []byte, rules []ExpectedMirrorRule) (*RuntimeConfigVerification, error) {
	var dump configDumpPayload
	if err := json.Unmarshal(raw, &dump); err != nil {
		return nil, fmt.Errorf("failed to decode Envoy config_dump JSON: %w", err)
	}

	result := &RuntimeConfigVerification{
		MatchedClusters: make(map[string]bool),
		ObservedMirrors: make(map[string]map[string]uint32),
	}

	for _, cfg := range dump.Configs {
		typeURL, _ := cfg["@type"].(string)
		switch {
		case strings.Contains(typeURL, "ClustersConfigDump"):
			extractDynamicClusters(cfg, result)
		case strings.Contains(typeURL, "ListenersConfigDump"):
			extractListenerRoutes(cfg, result)
		case strings.Contains(typeURL, "RoutesConfigDump"):
			extractRouteConfigs(cfg, result)
		}
	}

	for _, rule := range rules {
		if !result.MatchedClusters[rule.SourceCluster] {
			return result, fmt.Errorf("source cluster %q not active in Envoy config_dump", rule.SourceCluster)
		}
		if rule.MirrorPercentage > 0 {
			if !result.MatchedClusters[rule.TargetCluster] {
				return result, fmt.Errorf("target cluster %q not active in Envoy config_dump", rule.TargetCluster)
			}
			targets := result.ObservedMirrors[rule.SourceCluster]
			gotPct, ok := targets[rule.TargetCluster]
			if !ok {
				return result, fmt.Errorf("mirror policy %s -> %s not found in Envoy config_dump", rule.SourceCluster, rule.TargetCluster)
			}
			if gotPct != uint32(rule.MirrorPercentage) {
				return result, fmt.Errorf("mirror policy %s -> %s has percentage %d, expected %d",
					rule.SourceCluster, rule.TargetCluster, gotPct, rule.MirrorPercentage)
			}
		} else {
			if targets, ok := result.ObservedMirrors[rule.SourceCluster]; ok {
				if gotPct, has := targets[rule.TargetCluster]; has && gotPct > 0 {
					return result, fmt.Errorf("mirror policy %s -> %s still active at %d%%, expected 0%%",
						rule.SourceCluster, rule.TargetCluster, gotPct)
				}
			}
		}
	}

	return result, nil
}

func extractDynamicClusters(cfg map[string]any, result *RuntimeConfigVerification) {
	items, _ := cfg["dynamic_active_clusters"].([]any)
	for _, item := range items {
		m, _ := item.(map[string]any)
		if v, _ := m["version_info"].(string); v != "" {
			result.ClusterVersion = v
		}
		c, _ := m["cluster"].(map[string]any)
		if name, _ := c["name"].(string); name != "" {
			result.MatchedClusters[name] = true
		}
	}
}

func extractListenerRoutes(cfg map[string]any, result *RuntimeConfigVerification) {
	items, _ := cfg["dynamic_listeners"].([]any)
	for _, item := range items {
		m, _ := item.(map[string]any)
		active, _ := m["active_state"].(map[string]any)
		if v, _ := active["version_info"].(string); v != "" {
			result.RouteVersion = v
		}
		lis, _ := active["listener"].(map[string]any)
		chains, _ := lis["filter_chains"].([]any)
		for _, ch := range chains {
			chMap, _ := ch.(map[string]any)
			filters, _ := chMap["filters"].([]any)
			for _, f := range filters {
				fMap, _ := f.(map[string]any)
				typed, _ := fMap["typed_config"].(map[string]any)
				if rc, ok := typed["route_config"].(map[string]any); ok {
					extractVirtualHosts(rc, result)
				}
			}
		}
	}
}

func extractRouteConfigs(cfg map[string]any, result *RuntimeConfigVerification) {
	items, _ := cfg["dynamic_route_configs"].([]any)
	for _, item := range items {
		m, _ := item.(map[string]any)
		if v, _ := m["version_info"].(string); v != "" {
			result.RouteVersion = v
		}
		if rc, ok := m["route_config"].(map[string]any); ok {
			extractVirtualHosts(rc, result)
		}
	}
}

func extractVirtualHosts(rc map[string]any, result *RuntimeConfigVerification) {
	vhosts, _ := rc["virtual_hosts"].([]any)
	for _, vh := range vhosts {
		vhMap, _ := vh.(map[string]any)
		routes, _ := vhMap["routes"].([]any)
		for _, rt := range routes {
			rtMap, _ := rt.(map[string]any)
			action, _ := rtMap["route"].(map[string]any)
			srcCluster, _ := action["cluster"].(string)
			if srcCluster == "" {
				continue
			}
			mirrors, _ := action["request_mirror_policies"].([]any)
			for _, mp := range mirrors {
				mpMap, _ := mp.(map[string]any)
				tgtCluster, _ := mpMap["cluster"].(string)
				if tgtCluster == "" {
					continue
				}
				rf, _ := mpMap["runtime_fraction"].(map[string]any)
				dv, _ := rf["default_value"].(map[string]any)
				numFloat, _ := dv["numerator"].(float64)
				if _, ok := result.ObservedMirrors[srcCluster]; !ok {
					result.ObservedMirrors[srcCluster] = make(map[string]uint32)
				}
				result.ObservedMirrors[srcCluster][tgtCluster] = uint32(numFloat)
			}
		}
	}
}
