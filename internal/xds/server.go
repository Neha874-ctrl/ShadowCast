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
	TotalNacks    int64
}

// ConnectionTracker tracks Envoy xDS stream lifecycle, versions, and NACK errors.
type ConnectionTracker struct {
	mu            sync.RWMutex
	activeStreams map[int64]string
	lastNodeID    string
	lastVersion   string
	lastError     string
	lastUpdatedAt time.Time
	totalRequests int64
	totalNacks    int64
}

// NewConnectionTracker creates an initialized ConnectionTracker.
func NewConnectionTracker() *ConnectionTracker {
	return &ConnectionTracker{
		activeStreams: make(map[int64]string),
	}
}

// Snapshot returns a point-in-time copy of stream statistics.
func (c *ConnectionTracker) Snapshot() StreamStats {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return StreamStats{
		ActiveStreams: len(c.activeStreams),
		LastNodeID:    c.lastNodeID,
		LastVersion:   c.lastVersion,
		LastError:     c.lastError,
		LastUpdatedAt: c.lastUpdatedAt,
		TotalRequests: c.totalRequests,
		TotalNacks:    c.totalNacks,
	}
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
	if req.GetNode() != nil {
		c.lastNodeID = req.GetNode().GetId()
	}
	if req.GetVersionInfo() != "" {
		c.lastVersion = req.GetVersionInfo()
	}
	if req.GetErrorDetail() != nil {
		c.totalNacks++
		c.lastError = req.GetErrorDetail().GetMessage()
		log.Info("Envoy rejected xDS update", "streamID", id, "nodeID", c.lastNodeID, "error", c.lastError)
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
