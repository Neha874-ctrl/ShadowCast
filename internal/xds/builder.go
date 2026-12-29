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

func makeMirrorPolicies(policy *trafficv1alpha1.ShadowPolicy) []*route.RouteAction_RequestMirrorPolicy {
	if policy.Spec.MirrorPercentage <= 0 {
		return nil
	}
	mirrorPercent := min(uint32(policy.Spec.MirrorPercentage), 100)
	return []*route.RouteAction_RequestMirrorPolicy{
		{
			Cluster: policy.Spec.TargetService,
			RuntimeFraction: &core.RuntimeFractionalPercent{
				DefaultValue: &type_v3.FractionalPercent{
					Numerator:   mirrorPercent,
					Denominator: type_v3.FractionalPercent_HUNDRED,
				},
			},
		},
	}
}

func makeRouteForPolicy(policy *trafficv1alpha1.ShadowPolicy) *route.Route {
	var stripHeaders []string
	if shouldStripAuth(policy) {
		stripHeaders = []string{"authorization", "cookie"}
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
					Cluster: policy.Spec.SourceService,
				},
				RequestMirrorPolicies: makeMirrorPolicies(policy),
			},
		},
		RequestHeadersToRemove: stripHeaders,
	}
}

func makeRouteConfig(name string, policy *trafficv1alpha1.ShadowPolicy) *route.RouteConfiguration {
	return makeMultiPolicyRouteConfig(name, []*trafficv1alpha1.ShadowPolicy{policy})
}

func makeMultiPolicyRouteConfig(name string, policies []*trafficv1alpha1.ShadowPolicy) *route.RouteConfiguration {
	sorted := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policies))
	for _, p := range policies {
		if p != nil {
			sorted = append(sorted, p)
		}
	}
	// Deterministic order: header-restricted policies come before catch-all routes
	// so specific matches evaluate first; tie-break by namespace/name.
	sort.Slice(sorted, func(i, j int) bool {
		hi := len(sorted[i].Spec.Headers)
		hj := len(sorted[j].Spec.Headers)
		if hi != hj {
			return hi > hj
		}
		ki := sorted[i].Namespace + "/" + sorted[i].Name
		kj := sorted[j].Namespace + "/" + sorted[j].Name
		return ki < kj
	})

	routes := make([]*route.Route, 0, len(sorted)+1)
	// Group catch-all policies sharing the same primary cluster by merging mirror policies
	// so multiple concurrent policies targeting the same source service all take effect.
	mergedCatchAll := make(map[string]*route.Route)
	var catchAllOrder []string

	for _, p := range sorted {
		if len(p.Spec.Headers) > 0 {
			routes = append(routes, makeRouteForPolicy(p))
			continue
		}
		if existing, ok := mergedCatchAll[p.Spec.SourceService]; ok {
			action := existing.GetRoute()
			mirrors := makeMirrorPolicies(p)
			if len(mirrors) > 0 {
				action.RequestMirrorPolicies = append(action.RequestMirrorPolicies, mirrors...)
			}
			if shouldStripAuth(p) && len(existing.RequestHeadersToRemove) == 0 {
				existing.RequestHeadersToRemove = []string{"authorization", "cookie"}
			}
			existing.Name = existing.Name + "," + fmt.Sprintf("%s-%s", p.Namespace, p.Name)
		} else {
			r := makeRouteForPolicy(p)
			mergedCatchAll[p.Spec.SourceService] = r
			catchAllOrder = append(catchAllOrder, p.Spec.SourceService)
		}
	}

	sort.Strings(catchAllOrder)
	for _, src := range catchAllOrder {
		routes = append(routes, mergedCatchAll[src])
	}

	// Default fallback route: send unmatched traffic directly to primary without mirroring.
	if len(sorted) > 0 {
		primaryCluster := sorted[0].Spec.SourceService
		if len(catchAllOrder) > 0 {
			primaryCluster = catchAllOrder[0]
		}
		routes = append(routes, &route.Route{
			Name: "shadowcast-fallback",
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
		})
	}

	return &route.RouteConfiguration{
		Name: name,
		VirtualHosts: []*route.VirtualHost{
			{
				Name:    "shadowcast_vh",
				Domains: []string{"*", "127.0.0.1:*", "localhost:*"},
				Routes:  routes,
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
