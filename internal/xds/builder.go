package xds

import (
	"fmt"
	"sort"
	"strings"

	// Standard Protobuf
	"google.golang.org/protobuf/types/known/anypb"
	"google.golang.org/protobuf/types/known/durationpb"

	// Envoy v3 Configs
	cluster "github.com/envoyproxy/go-control-plane/envoy/config/cluster/v3"
	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	endpoint "github.com/envoyproxy/go-control-plane/envoy/config/endpoint/v3"
	listener "github.com/envoyproxy/go-control-plane/envoy/config/listener/v3"
	route "github.com/envoyproxy/go-control-plane/envoy/config/route/v3"
	routerv3 "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/http/router/v3"
	hcm "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/network/http_connection_manager/v3"
	type_v3 "github.com/envoyproxy/go-control-plane/envoy/type/v3"

	// Control Plane Well-Known Names
	"github.com/envoyproxy/go-control-plane/pkg/wellknown"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
)

const (
	// StripAuthAnnotation controls whether sensitive headers (authorization, cookie)
	// are stripped from routes before dispatching upstream. Defaults to true when omitted.
	StripAuthAnnotation = "shadowcast.io/strip-auth"

	// SessionIDAnnotation optionally identifies the ShadowCast session owning a ShadowPolicy
	// so Envoy can propagate X-Shadow-Session-ID on unmerged routes for Diferencia attribution.
	SessionIDAnnotation = "shadowcast.io/session-id"

	// DefaultListenerPort preserves backward compatibility with config/envoy and existing tests.
	DefaultListenerPort uint32 = 10000

	// DefaultIngressName is the canonical listener name served to Envoy.
	DefaultIngressName = "ingress_listener"

	// DefaultRouteConfigName is the canonical route configuration name served to Envoy.
	DefaultRouteConfigName = "local_route"
)

func shouldStripAuth(policy *trafficv1alpha1.ShadowPolicy) bool {
	if policy == nil || policy.Annotations == nil {
		return true
	}
	v, ok := policy.Annotations[StripAuthAnnotation]
	if !ok {
		return true
	}
	return !strings.EqualFold(v, "false")
}

func makeCluster(name string, host string, port uint32, discoveryType cluster.Cluster_DiscoveryType) *cluster.Cluster {
	return &cluster.Cluster{
		Name:                 name,
		ConnectTimeout:       durationpb.New(2 * 1000000000), // 2s
		ClusterDiscoveryType: &cluster.Cluster_Type{Type: discoveryType},
		DnsLookupFamily:      cluster.Cluster_V4_ONLY,
		LbPolicy:             cluster.Cluster_ROUND_ROBIN,
		LoadAssignment: &endpoint.ClusterLoadAssignment{
			ClusterName: name,
			Endpoints: []*endpoint.LocalityLbEndpoints{
				{
					LbEndpoints: []*endpoint.LbEndpoint{
						{
							HostIdentifier: &endpoint.LbEndpoint_Endpoint{
								Endpoint: &endpoint.Endpoint{
									Address: &core.Address{
										Address: &core.Address_SocketAddress{
											SocketAddress: &core.SocketAddress{
												Protocol: core.SocketAddress_TCP,
												Address:  host,
												PortSpecifier: &core.SocketAddress_PortValue{
													PortValue: port,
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
}

func buildHeaderMatchers(policy *trafficv1alpha1.ShadowPolicy) []*route.HeaderMatcher {
	var headerMatchers []*route.HeaderMatcher
	for _, h := range policy.Spec.Headers {
		matchValue := h.Value
		if h.Exact != "" {
			matchValue = h.Exact
		}

		if matchValue != "" {
			headerMatchers = append(headerMatchers, &route.HeaderMatcher{
				Name: h.Name,
				HeaderMatchSpecifier: &route.HeaderMatcher_ExactMatch{
					ExactMatch: matchValue, //nolint:staticcheck
				},
			})
		} else {
			headerMatchers = append(headerMatchers, &route.HeaderMatcher{
				Name: h.Name,
				HeaderMatchSpecifier: &route.HeaderMatcher_PresentMatch{
					PresentMatch: true,
				},
			})
		}
	}
	return headerMatchers
}

func makeMirrorPolicies(targetCluster string, mirrorPercentage int32) []*route.RouteAction_RequestMirrorPolicy {
	if mirrorPercentage <= 0 {
		return nil
	}
	mirrorPercent := min(uint32(mirrorPercentage), 100)
	return []*route.RouteAction_RequestMirrorPolicy{
		{
			Cluster: targetCluster,
			RuntimeFraction: &core.RuntimeFractionalPercent{
				DefaultValue: &type_v3.FractionalPercent{
					Numerator:   mirrorPercent,
					Denominator: type_v3.FractionalPercent_HUNDRED,
				},
			},
		},
	}
}

func makeRouteForPolicy(policy *trafficv1alpha1.ShadowPolicy, sourceCluster, targetCluster string) *route.Route {
	var stripHeaders []string
	if shouldStripAuth(policy) {
		stripHeaders = []string{"authorization", "cookie"}
	}

	var addHeaders []*core.HeaderValueOption
	if policy != nil && policy.Annotations != nil {
		if sid := strings.TrimSpace(policy.Annotations[SessionIDAnnotation]); sid != "" {
			addHeaders = append(addHeaders, &core.HeaderValueOption{
				Header: &core.HeaderValue{
					Key:   "X-Shadow-Session-ID",
					Value: sid,
				},
				AppendAction: core.HeaderValueOption_OVERWRITE_IF_EXISTS_OR_ADD,
			})
		}
	}

	return &route.Route{
		Name: fmt.Sprintf("shadowpolicy-%s-%s", policy.Namespace, policy.Name),
		Match: &route.RouteMatch{
			PathSpecifier: &route.RouteMatch_Prefix{
				Prefix: "/",
			},
			Headers: buildHeaderMatchers(policy),
		},
		Action: &route.Route_Route{
			Route: &route.RouteAction{
				ClusterSpecifier: &route.RouteAction_Cluster{
					Cluster: sourceCluster,
				},
				RequestMirrorPolicies: makeMirrorPolicies(targetCluster, policy.Spec.MirrorPercentage),
			},
		},
		RequestHeadersToRemove: stripHeaders,
		RequestHeadersToAdd:    addHeaders,
	}
}

func makeRouteConfig(name string, policy *trafficv1alpha1.ShadowPolicy) *route.RouteConfiguration {
	resolved := []resolvedPolicy{{
		policy:        policy,
		sourceCluster: policy.Spec.SourceService,
		targetCluster: policy.Spec.TargetService,
	}}
	return makeMultiPolicyRouteConfig(name, resolved)
}

func domainsForSource(sourceService, namespace string) []string {
	seen := make(map[string]bool)
	var out []string
	add := func(d string) {
		if d != "" && !seen[d] {
			seen[d] = true
			out = append(out, d)
		}
	}
	add(sourceService)
	add(sourceService + ":*")
	if namespace != "" {
		add(fmt.Sprintf("%s.%s", sourceService, namespace))
		add(fmt.Sprintf("%s.%s:*", sourceService, namespace))
		add(fmt.Sprintf("%s.%s.svc.cluster.local", sourceService, namespace))
		add(fmt.Sprintf("%s.%s.svc.cluster.local:*", sourceService, namespace))
	}
	return out
}

func buildRoutesForSource(sourceCluster string, entries []resolvedPolicy) []*route.Route {
	// Sort deterministically: header-restricted policies first (most specific),
	// then catch-all policies; tie-break by namespace/name.
	sort.Slice(entries, func(i, j int) bool {
		hi := len(entries[i].policy.Spec.Headers)
		hj := len(entries[j].policy.Spec.Headers)
		if hi != hj {
			return hi > hj
		}
		ki := entries[i].policy.Namespace + "/" + entries[i].policy.Name
		kj := entries[j].policy.Namespace + "/" + entries[j].policy.Name
		return ki < kj
	})

	routes := make([]*route.Route, 0, len(entries)+1)
	var mergedCatchAll *route.Route
	seenTargets := make(map[string]bool)

	for _, entry := range entries {
		p := entry.policy
		if len(p.Spec.Headers) > 0 {
			routes = append(routes, makeRouteForPolicy(p, entry.sourceCluster, entry.targetCluster))
			continue
		}

		if mergedCatchAll == nil {
			r := makeRouteForPolicy(p, entry.sourceCluster, entry.targetCluster)
			if p.Spec.MirrorPercentage > 0 {
				seenTargets[entry.targetCluster] = true
			}
			mergedCatchAll = r
			continue
		}

		// Merge distinct shadow targets sharing the same source cluster onto one catch-all route
		// so multiple non-conflicting policies all take effect without duplicate route names.
		if p.Spec.MirrorPercentage > 0 && !seenTargets[entry.targetCluster] {
			action := mergedCatchAll.GetRoute()
			action.RequestMirrorPolicies = append(
				action.RequestMirrorPolicies,
				makeMirrorPolicies(entry.targetCluster, p.Spec.MirrorPercentage)...,
			)
			seenTargets[entry.targetCluster] = true
		}
		if shouldStripAuth(p) && len(mergedCatchAll.RequestHeadersToRemove) == 0 {
			mergedCatchAll.RequestHeadersToRemove = []string{"authorization", "cookie"}
		}
		// Never stamp a single session's X-Shadow-Session-ID onto a merged route shared by
		// multiple catch-all policies; Envoy cluster names disambiguate them instead.
		mergedCatchAll.RequestHeadersToAdd = nil
		mergedCatchAll.Name = mergedCatchAll.Name + "," + fmt.Sprintf("%s-%s", p.Namespace, p.Name)
	}

	if mergedCatchAll != nil {
		// Sort merged mirror policies deterministically by cluster name.
		mirrors := mergedCatchAll.GetRoute().GetRequestMirrorPolicies()
		sort.Slice(mirrors, func(i, j int) bool {
			return mirrors[i].GetCluster() < mirrors[j].GetCluster()
		})
		routes = append(routes, mergedCatchAll)
	}

	// Primary-only fallback within this source's virtual host when header rules didn't match.
	routes = append(routes, &route.Route{
		Name: fmt.Sprintf("shadowcast-fallback-%s", sourceCluster),
		Match: &route.RouteMatch{
			PathSpecifier: &route.RouteMatch_Prefix{
				Prefix: "/",
			},
		},
		Action: &route.Route_Route{
			Route: &route.RouteAction{
				ClusterSpecifier: &route.RouteAction_Cluster{
					Cluster: sourceCluster,
				},
			},
		},
	})
	return routes
}

func makeMultiPolicyRouteConfig(name string, entries []resolvedPolicy) *route.RouteConfiguration {
	if len(entries) == 0 {
		return makeBaselineRouteConfig(name)
	}

	bySource := make(map[string][]resolvedPolicy)
	for _, entry := range entries {
		if entry.policy == nil {
			continue
		}
		bySource[entry.sourceCluster] = append(bySource[entry.sourceCluster], entry)
	}

	sourceClusters := make([]string, 0, len(bySource))
	for sc := range bySource {
		sourceClusters = append(sourceClusters, sc)
	}
	sort.Strings(sourceClusters)

	// Single distinct source cluster: match all hosts ("*") for full backward compatibility
	// with localhost / port-forward requests.
	if len(sourceClusters) == 1 {
		sc := sourceClusters[0]
		return &route.RouteConfiguration{
			Name: name,
			VirtualHosts: []*route.VirtualHost{
				{
					Name:    "shadowcast_vh",
					Domains: []string{"*", "127.0.0.1:*", "localhost:*"},
					Routes:  buildRoutesForSource(sc, bySource[sc]),
				},
			},
		}
	}

	// Multiple distinct source clusters: isolate each source into its own host-based VirtualHost
	// so policies for payment-primary and order-primary never shadow each other!
	vhosts := make([]*route.VirtualHost, 0, len(sourceClusters)+1)
	for _, sc := range sourceClusters {
		srcEntries := bySource[sc]
		sort.Slice(srcEntries, func(i, j int) bool {
			return srcEntries[i].policy.Namespace+"/"+srcEntries[i].policy.Name <
				srcEntries[j].policy.Namespace+"/"+srcEntries[j].policy.Name
		})
		domains := domainsForSource(srcEntries[0].policy.Spec.SourceService, srcEntries[0].policy.Namespace)
		vhosts = append(vhosts, &route.VirtualHost{
			Name:    fmt.Sprintf("shadowcast_vh_%s", sc),
			Domains: domains,
			Routes:  buildRoutesForSource(sc, srcEntries),
		})
	}

	// Explicit default VirtualHost for unmatched Host headers: do NOT silently misroute
	// one service's traffic to another service's cluster.
	vhosts = append(vhosts, &route.VirtualHost{
		Name:    "shadowcast_unmatched_vh",
		Domains: []string{"*"},
		Routes: []*route.Route{
			{
				Name: "shadowcast-unmatched-host",
				Match: &route.RouteMatch{
					PathSpecifier: &route.RouteMatch_Prefix{
						Prefix: "/",
					},
				},
				Action: &route.Route_DirectResponse{
					DirectResponse: &route.DirectResponseAction{
						Status: 404,
						Body: &core.DataSource{
							Specifier: &core.DataSource_InlineString{
								InlineString: "ShadowCast: no matching ShadowPolicy VirtualHost for this Host header\n",
							},
						},
					},
				},
			},
		},
	})

	return &route.RouteConfiguration{
		Name:         name,
		VirtualHosts: vhosts,
	}
}

// makeBaselineRouteConfig creates a valid, zero-cluster route configuration when no
// ShadowPolicies exist and no explicit DefaultPrimaryService is configured.
func makeBaselineRouteConfig(name string) *route.RouteConfiguration {
	return &route.RouteConfiguration{
		Name: name,
		VirtualHosts: []*route.VirtualHost{
			{
				Name:    "shadowcast_baseline_vh",
				Domains: []string{"*"},
				Routes: []*route.Route{
					{
						Name: "shadowcast-baseline-no-policy",
						Match: &route.RouteMatch{
							PathSpecifier: &route.RouteMatch_Prefix{
								Prefix: "/",
							},
						},
						Action: &route.Route_DirectResponse{
							DirectResponse: &route.DirectResponseAction{
								Status: 503,
								Body: &core.DataSource{
									Specifier: &core.DataSource_InlineString{
										InlineString: "ShadowCast baseline: no active ShadowPolicy configured\n",
									},
								},
							},
						},
					},
				},
			},
		},
	}
}

func makePrimaryOnlyRouteConfig(name string, primaryCluster string) *route.RouteConfiguration {
	return &route.RouteConfiguration{
		Name: name,
		VirtualHosts: []*route.VirtualHost{
			{
				Name:    "primary_vh",
				Domains: []string{"*"},
				Routes: []*route.Route{
					{
						Name: "shadowcast-primary-only",
						Match: &route.RouteMatch{
							PathSpecifier: &route.RouteMatch_Prefix{
								Prefix: "/",
							},
						},
						Action: &route.Route_Route{
							Route: &route.RouteAction{
								ClusterSpecifier: &route.RouteAction_Cluster{
									Cluster: primaryCluster,
								},
							},
						},
					},
				},
			},
		},
	}
}

func makeHTTPListener(listenerName string, port uint32, routeConfig *route.RouteConfiguration) (*listener.Listener, error) {
	routerConfig, err := anypb.New(&routerv3.Router{})
	if err != nil {
		return nil, fmt.Errorf("failed to marshal router filter: %w", err)
	}

	manager := &hcm.HttpConnectionManager{
		CodecType:  hcm.HttpConnectionManager_AUTO,
		StatPrefix: "ingress_http",
		RouteSpecifier: &hcm.HttpConnectionManager_RouteConfig{
			RouteConfig: routeConfig,
		},
		HttpFilters: []*hcm.HttpFilter{
			{
				Name: wellknown.Router,
				ConfigType: &hcm.HttpFilter_TypedConfig{
					TypedConfig: routerConfig,
				},
			},
		},
	}

	pbst, err := anypb.New(manager)
	if err != nil {
		return nil, fmt.Errorf("failed to marshal http connection manager: %w", err)
	}

	return &listener.Listener{
		Name: listenerName,
		Address: &core.Address{
			Address: &core.Address_SocketAddress{
				SocketAddress: &core.SocketAddress{
					Protocol: core.SocketAddress_TCP,
					Address:  "0.0.0.0",
					PortSpecifier: &core.SocketAddress_PortValue{
						PortValue: port,
					},
				},
			},
		},
		FilterChains: []*listener.FilterChain{
			{
				Filters: []*listener.Filter{
					{
						Name: wellknown.HTTPConnectionManager,
						ConfigType: &listener.Filter_TypedConfig{
							TypedConfig: pbst,
						},
					},
				},
			},
		},
	}, nil
}
