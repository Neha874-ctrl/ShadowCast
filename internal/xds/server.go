package xds

import (
	"context"
	"fmt"
	"net"
	"sync"
	"time"

	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	clusterservice "github.com/envoyproxy/go-control-plane/envoy/service/cluster/v3"
	discoverygrpc "github.com/envoyproxy/go-control-plane/envoy/service/discovery/v3"
	endpointservice "github.com/envoyproxy/go-control-plane/envoy/service/endpoint/v3"
	listenerservice "github.com/envoyproxy/go-control-plane/envoy/service/listener/v3"
	routeservice "github.com/envoyproxy/go-control-plane/envoy/service/route/v3"
	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resource "github.com/envoyproxy/go-control-plane/pkg/resource/v3"
	serverv3 "github.com/envoyproxy/go-control-plane/pkg/server/v3"
	"google.golang.org/grpc"
	ctrl "sigs.k8s.io/controller-runtime"
)

var log = ctrl.Log.WithName("xds-server")

// StreamStats summarizes xDS stream connectivity and ACK/NACK state for diagnostics.
type StreamStats struct {
	ActiveStreams int
	LastNodeID    string
	LastVersion   string
	LastError     string
	LastUpdatedAt time.Time
	TotalRequests int64
	TotalAcks     int64
	TotalNacks    int64
	AckedVersions map[string]map[string]string // nodeID -> typeURL -> version
}

// ConnectionTracker tracks Envoy xDS stream lifecycle, per-node ACKed versions, and NACK errors.
type ConnectionTracker struct {
	mu            sync.RWMutex
	activeStreams map[int64]string
	lastNodeID    string
	lastVersion   string
	lastError     string
	nodeErrors    map[string]string
	ackedVersions map[string]map[string]string // nodeID -> typeURL -> version
	lastUpdatedAt time.Time
	totalRequests int64
	totalAcks     int64
	totalNacks    int64
}

// NewConnectionTracker creates an initialized ConnectionTracker.
func NewConnectionTracker() *ConnectionTracker {
	return &ConnectionTracker{
		activeStreams: make(map[int64]string),
		nodeErrors:    make(map[string]string),
		ackedVersions: make(map[string]map[string]string),
	}
}

// Snapshot returns a point-in-time copy of stream statistics.
func (c *ConnectionTracker) Snapshot() StreamStats {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ackedCopy := make(map[string]map[string]string, len(c.ackedVersions))
	for node, byType := range c.ackedVersions {
		m := make(map[string]string, len(byType))
		for t, v := range byType {
			m[t] = v
		}
		ackedCopy[node] = m
	}
	return StreamStats{
		ActiveStreams: len(c.activeStreams),
		LastNodeID:    c.lastNodeID,
		LastVersion:   c.lastVersion,
		LastError:     c.lastError,
		LastUpdatedAt: c.lastUpdatedAt,
		TotalRequests: c.totalRequests,
		TotalAcks:     c.totalAcks,
		TotalNacks:    c.totalNacks,
		AckedVersions: ackedCopy,
	}
}

// HasActiveStream reports whether at least one xDS stream is currently open.
func (c *ConnectionTracker) HasActiveStream() bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return len(c.activeStreams) > 0
}

// HasAckedVersion reports whether nodeID has ACKed the given snapshot version
// without a subsequent NACK error on CDS, RDS, or LDS (for any tracked resource type,
// requiring ClusterType and ListenerType when multiple types are tracked).
func (c *ConnectionTracker) HasAckedVersion(nodeID, version string) bool {
	if version == "" {
		return false
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	if c.nodeErrors[nodeID] != "" {
		return false
	}
	byType := c.ackedVersions[nodeID]
	if len(byType) == 0 {
		return false
	}
	// Require Cluster and Listener ACKs when present, and all tracked types must match version.
	if _, hasCDS := byType[resource.ClusterType]; !hasCDS {
		return false
	}
	if _, hasLDS := byType[resource.ListenerType]; !hasLDS {
		return false
	}
	for _, v := range byType {
		if v != version {
			return false
		}
	}
	return true
}

// LastNackForNode returns the most recent NACK error message recorded for nodeID, if any.
func (c *ConnectionTracker) LastNackForNode(nodeID string) string {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.nodeErrors[nodeID]
}

func (c *ConnectionTracker) OnStreamOpen(_ context.Context, id int64, typeURL string) error {
	c.mu.Lock()
	c.activeStreams[id] = typeURL
	c.lastUpdatedAt = time.Now().UTC()
	c.mu.Unlock()
	log.V(1).Info("Opened xDS stream", "streamID", id, "typeURL", typeURL)
	return nil
}

func (c *ConnectionTracker) OnStreamClosed(id int64, node *core.Node) {
	c.mu.Lock()
	delete(c.activeStreams, id)
	c.lastUpdatedAt = time.Now().UTC()
	c.mu.Unlock()
	nodeID := ""
	if node != nil {
		nodeID = node.GetId()
	}
	log.V(1).Info("Closed xDS stream", "streamID", id, "nodeID", nodeID)
}

func (c *ConnectionTracker) OnDeltaStreamOpen(_ context.Context, id int64, typeURL string) error {
	return c.OnStreamOpen(context.Background(), id, typeURL)
}

func (c *ConnectionTracker) OnDeltaStreamClosed(id int64, node *core.Node) {
	c.OnStreamClosed(id, node)
}

func (c *ConnectionTracker) OnStreamRequest(id int64, req *discoverygrpc.DiscoveryRequest) error {
	c.mu.Lock()
	c.totalRequests++
	nodeID := ""
	if req.GetNode() != nil {
		nodeID = req.GetNode().GetId()
		c.lastNodeID = nodeID
	}
	typeURL := req.GetTypeUrl()
	version := req.GetVersionInfo()
	if req.GetErrorDetail() != nil {
		c.totalNacks++
		errMsg := req.GetErrorDetail().GetMessage()
		c.lastError = errMsg
		if nodeID != "" {
			c.nodeErrors[nodeID] = errMsg
		}
		log.Info("Envoy rejected xDS update", "streamID", id, "nodeID", nodeID, "typeURL", typeURL, "error", errMsg)
	} else if version != "" {
		c.totalAcks++
		c.lastVersion = version
		if nodeID != "" {
			if _, ok := c.ackedVersions[nodeID]; !ok {
				c.ackedVersions[nodeID] = make(map[string]string)
			}
			c.ackedVersions[nodeID][typeURL] = version
			delete(c.nodeErrors, nodeID)
		}
		log.V(1).Info("Envoy ACKed xDS update", "streamID", id, "nodeID", nodeID, "typeURL", typeURL, "version", version)
	}
	c.lastUpdatedAt = time.Now().UTC()
	c.mu.Unlock()
	return nil
}

func (c *ConnectionTracker) OnStreamResponse(_ context.Context, id int64, req *discoverygrpc.DiscoveryRequest, resp *discoverygrpc.DiscoveryResponse) {
	log.V(1).Info("Sent xDS response", "streamID", id, "nodeID", req.GetNode().GetId(), "version", resp.GetVersionInfo(), "typeURL", resp.GetTypeUrl())
}

func (c *ConnectionTracker) OnStreamDeltaRequest(_ int64, _ *discoverygrpc.DeltaDiscoveryRequest) error {
	return nil
}

func (c *ConnectionTracker) OnStreamDeltaResponse(_ int64, _ *discoverygrpc.DeltaDiscoveryRequest, _ *discoverygrpc.DeltaDiscoveryResponse) {
}

func (c *ConnectionTracker) OnFetchRequest(_ context.Context, _ *discoverygrpc.DiscoveryRequest) error {
	return nil
}

func (c *ConnectionTracker) OnFetchResponse(_ *discoverygrpc.DiscoveryRequest, _ *discoverygrpc.DiscoveryResponse) {
}

// RunServer starts the xDS gRPC control plane server on the specified port.
func RunServer(ctx context.Context, cache cachev3.SnapshotCache, port int) error {
	return RunServerWithCallbacks(ctx, cache, port, NewConnectionTracker())
}

// RunServerWithCallbacks starts the xDS gRPC server with explicit Envoy stream callbacks.
func RunServerWithCallbacks(ctx context.Context, cache cachev3.SnapshotCache, port int, callbacks serverv3.Callbacks) error {
	srv := serverv3.NewServer(ctx, cache, callbacks)

	grpcServer := grpc.NewServer()
	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", port))
	if err != nil {
		return fmt.Errorf("failed to listen on port %d: %w", port, err)
	}

	// Register Envoy xDS v3 Services
	discoverygrpc.RegisterAggregatedDiscoveryServiceServer(grpcServer, srv)
	endpointservice.RegisterEndpointDiscoveryServiceServer(grpcServer, srv)
	clusterservice.RegisterClusterDiscoveryServiceServer(grpcServer, srv)
	routeservice.RegisterRouteDiscoveryServiceServer(grpcServer, srv)
	listenerservice.RegisterListenerDiscoveryServiceServer(grpcServer, srv)

	log.Info("Starting xDS gRPC server", "port", port)

	go func() {
		<-ctx.Done()
		log.Info("Stopping xDS gRPC server")
		grpcServer.GracefulStop()
	}()

	if err := grpcServer.Serve(lis); err != nil && ctx.Err() == nil {
		return fmt.Errorf("xDS gRPC server error: %w", err)
	}

	return nil
}
