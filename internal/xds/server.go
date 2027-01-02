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

// SyncState describes the ACK/NACK status of a specific resource type for an Envoy node.
type SyncState string

const (
	SyncStateUnknown SyncState = "UNKNOWN"
	SyncStatePending SyncState = "PENDING"
	SyncStateAcked   SyncState = "ACKED"
	SyncStateNacked  SyncState = "NACKED"
)

// ResourceSyncStatus records per-(nodeID, typeURL) delivery, ACK, and NACK telemetry.
type ResourceSyncStatus struct {
	TypeURL         string
	State           SyncState
	SentVersion     string
	AckedVersion    string
	LastGoodVersion string
	NackVersion     string
	NackError       string
	LastResponseAt  time.Time
}

// NodeSyncStatus summarizes xDS stream health and resource sync state for a single Envoy node.
type NodeSyncStatus struct {
	NodeID       string
	Connected    bool
	Resources    map[string]ResourceSyncStatus
	LastUpdateAt time.Time
}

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
	Nodes         map[string]NodeSyncStatus
}

// ConnectionTracker tracks Envoy xDS stream lifecycle, per-node per-type ACKed versions,
// NACK details, last-known-good versions, and stale response rejection.
// Optional onChange callback is invoked outside c.mu whenever a node connects,
// disconnects, ACKs, or NACKs so controllers can asynchronously refresh CR status.
type ConnectionTracker struct {
	mu            sync.RWMutex
	activeStreams map[int64]string
	streamNodes   map[int64]string
	nodes         map[string]*nodeTrackerState
	onChange      func(nodeID string)
	lastNodeID    string
	lastVersion   string
	lastError     string
	lastUpdatedAt time.Time
	totalRequests int64
	totalAcks     int64
	totalNacks    int64
}

type nodeTrackerState struct {
	everConnected    bool
	connectedStreams map[int64]struct{}
	resources        map[string]*ResourceSyncStatus
	lastUpdateAt     time.Time
}

// SetOnChange registers a non-blocking callback invoked whenever a node's stream
// connectivity or ACK/NACK state changes. Safe to call before or after streams open.
func (c *ConnectionTracker) SetOnChange(fn func(nodeID string)) {
	c.mu.Lock()
	c.onChange = fn
	c.mu.Unlock()
}

func (c *ConnectionTracker) notify(nodeID string) {
	c.mu.RLock()
	fn := c.onChange
	c.mu.RUnlock()
	if fn != nil {
		fn(nodeID)
	}
}

// NewConnectionTracker creates an initialized ConnectionTracker.
func NewConnectionTracker() *ConnectionTracker {
	return &ConnectionTracker{
		activeStreams: make(map[int64]string),
		streamNodes:   make(map[int64]string),
		nodes:         make(map[string]*nodeTrackerState),
	}
}

func (c *ConnectionTracker) ensureNodeLocked(nodeID string) *nodeTrackerState {
	ns, ok := c.nodes[nodeID]
	if !ok {
		ns = &nodeTrackerState{
			connectedStreams: make(map[int64]struct{}),
			resources:        make(map[string]*ResourceSyncStatus),
		}
		c.nodes[nodeID] = ns
	}
	return ns
}

func (c *ConnectionTracker) ensureResourceLocked(ns *nodeTrackerState, typeURL string) *ResourceSyncStatus {
	rs, ok := ns.resources[typeURL]
	if !ok {
		rs = &ResourceSyncStatus{
			TypeURL: typeURL,
			State:   SyncStateUnknown,
		}
		ns.resources[typeURL] = rs
	}
	return rs
}

// Snapshot returns a point-in-time deep copy of stream and per-node statistics.
func (c *ConnectionTracker) Snapshot() StreamStats {
	c.mu.RLock()
	defer c.mu.RUnlock()

	ackedCopy := make(map[string]map[string]string, len(c.nodes))
	nodesCopy := make(map[string]NodeSyncStatus, len(c.nodes))
	for nodeID, ns := range c.nodes {
		byType := make(map[string]string, len(ns.resources))
		resCopy := make(map[string]ResourceSyncStatus, len(ns.resources))
		for t, rs := range ns.resources {
			if rs.AckedVersion != "" {
				byType[t] = rs.AckedVersion
			}
			resCopy[t] = *rs
		}
		if len(byType) > 0 {
			ackedCopy[nodeID] = byType
		}
		nodesCopy[nodeID] = NodeSyncStatus{
			NodeID:       nodeID,
			Connected:    len(ns.connectedStreams) > 0,
			Resources:    resCopy,
			LastUpdateAt: ns.lastUpdateAt,
		}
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
		Nodes:         nodesCopy,
	}
}

// NodeStatus returns a deep copy of synchronization status for nodeID.
func (c *ConnectionTracker) NodeStatus(nodeID string) (NodeSyncStatus, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ns, ok := c.nodes[nodeID]
	if !ok {
		return NodeSyncStatus{NodeID: nodeID}, false
	}
	resCopy := make(map[string]ResourceSyncStatus, len(ns.resources))
	for t, rs := range ns.resources {
		resCopy[t] = *rs
	}
	return NodeSyncStatus{
		NodeID:       nodeID,
		Connected:    len(ns.connectedStreams) > 0,
		Resources:    resCopy,
		LastUpdateAt: ns.lastUpdateAt,
	}, true
}

// HasActiveStream reports whether at least one xDS stream is currently open.
func (c *ConnectionTracker) HasActiveStream() bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return len(c.activeStreams) > 0
}

// IsNodeConnected reports whether nodeID currently has at least one active xDS stream.
func (c *ConnectionTracker) IsNodeConnected(nodeID string) bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ns, ok := c.nodes[nodeID]
	return ok && len(ns.connectedStreams) > 0
}

// HasNodeEverConnected reports whether nodeID has ever opened an identified xDS stream.
func (c *ConnectionTracker) HasNodeEverConnected(nodeID string) bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ns, ok := c.nodes[nodeID]
	return ok && ns.everConnected
}

// HasAckedVersion reports whether nodeID is currently connected and has cleanly ACKed
// version for CDS and LDS (and every other tracked resource type) with NO active NACK.
func (c *ConnectionTracker) HasAckedVersion(nodeID, version string) bool {
	if version == "" {
		return false
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	ns, ok := c.nodes[nodeID]
	if !ok || len(ns.connectedStreams) == 0 || len(ns.resources) == 0 {
		return false
	}
	cds, hasCDS := ns.resources[resource.ClusterType]
	lds, hasLDS := ns.resources[resource.ListenerType]
	if !hasCDS || !hasLDS {
		return false
	}
	if cds.State != SyncStateAcked || cds.AckedVersion != version {
		return false
	}
	if lds.State != SyncStateAcked || lds.AckedVersion != version {
		return false
	}
	for _, rs := range ns.resources {
		if rs.State == SyncStateNacked {
			return false
		}
		if rs.State == SyncStateAcked && rs.AckedVersion != version {
			return false
		}
		if rs.SentVersion != "" && rs.SentVersion != rs.AckedVersion {
			return false
		}
	}
	return true
}

// LastNackForNode returns the most recent active NACK error message (with resource type)
// recorded for nodeID. A subsequent ACK on a different resource type does NOT clear it.
func (c *ConnectionTracker) LastNackForNode(nodeID string) string {
	c.mu.RLock()
	defer c.mu.RUnlock()
	ns, ok := c.nodes[nodeID]
	if !ok {
		return ""
	}
	for _, rs := range ns.resources {
		if rs.State == SyncStateNacked && rs.NackError != "" {
			return fmt.Sprintf("%s (type=%s version=%s)", rs.NackError, rs.TypeURL, rs.NackVersion)
		}
	}
	return ""
}

// RecordPublishedVersion marks the expected latest snapshot version sent/published for nodeID
// so out-of-order stale ACKs for older versions cannot falsely mark the node synchronized.
func (c *ConnectionTracker) RecordPublishedVersion(nodeID, version string) {
	if nodeID == "" || version == "" {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	ns := c.ensureNodeLocked(nodeID)
	for _, typeURL := range []string{resource.ClusterType, resource.ListenerType} {
		rs := c.ensureResourceLocked(ns, typeURL)
		if rs.SentVersion != version {
			rs.SentVersion = version
			if rs.AckedVersion != version && rs.State != SyncStateNacked {
				rs.State = SyncStatePending
			}
		}
	}
	ns.lastUpdateAt = time.Now().UTC()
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
	nodeID := c.streamNodes[id]
	delete(c.streamNodes, id)
	if node != nil && node.GetId() != "" {
		nodeID = node.GetId()
	}
	if nodeID != "" {
		if ns, ok := c.nodes[nodeID]; ok {
			delete(ns.connectedStreams, id)
			ns.lastUpdateAt = time.Now().UTC()
		}
	}
	c.lastUpdatedAt = time.Now().UTC()
	c.mu.Unlock()
	log.V(1).Info("Closed xDS stream", "streamID", id, "nodeID", nodeID)
	if nodeID != "" {
		c.notify(nodeID)
	}
}

func (c *ConnectionTracker) OnDeltaStreamOpen(_ context.Context, id int64, typeURL string) error {
	return c.OnStreamOpen(context.Background(), id, typeURL)
}

func (c *ConnectionTracker) OnDeltaStreamClosed(id int64, node *core.Node) {
	c.OnStreamClosed(id, node)
}

func (c *ConnectionTracker) OnStreamRequest(id int64, req *discoverygrpc.DiscoveryRequest) error {
	now := time.Now().UTC()
	var notifyNodeID string

	c.mu.Lock()
	c.totalRequests++
	nodeID := ""
	if req.GetNode() != nil {
		nodeID = req.GetNode().GetId()
		c.lastNodeID = nodeID
	}
	typeURL := req.GetTypeUrl()
	version := req.GetVersionInfo()

	if nodeID != "" {
		ns := c.ensureNodeLocked(nodeID)
		ns.everConnected = true
		_, wasConnected := ns.connectedStreams[id]
		c.streamNodes[id] = nodeID
		ns.connectedStreams[id] = struct{}{}
		ns.lastUpdateAt = now
		if !wasConnected {
			notifyNodeID = nodeID
		}

		if req.GetErrorDetail() != nil {
			rs := c.ensureResourceLocked(ns, typeURL)
			c.totalNacks++
			errMsg := req.GetErrorDetail().GetMessage()
			c.lastError = errMsg
			rs.State = SyncStateNacked
			rs.NackError = errMsg
			rs.NackVersion = version
			rs.LastResponseAt = now
			notifyNodeID = nodeID
			// Preserve rs.LastGoodVersion untouched so operators know the last accepted version.
			log.Info("Envoy rejected xDS update",
				"streamID", id, "nodeID", nodeID, "typeURL", typeURL,
				"nackVersion", version, "lastGoodVersion", rs.LastGoodVersion, "error", errMsg)
		} else if version != "" {
			rs := c.ensureResourceLocked(ns, typeURL)
			c.totalAcks++
			c.lastVersion = version
			rs.LastResponseAt = now
			// Guard against stale ACKs: if a newer SentVersion is already tracked,
			// do NOT overwrite State back to ACKED or clear a newer pending/NACKed state.
			if rs.SentVersion != "" && version != rs.SentVersion {
				rs.LastGoodVersion = version
				log.V(1).Info("Ignored stale xDS ACK for older version",
					"streamID", id, "nodeID", nodeID, "typeURL", typeURL,
					"ackedVersion", version, "expectedVersion", rs.SentVersion)
			} else {
				rs.AckedVersion = version
				rs.LastGoodVersion = version
				rs.State = SyncStateAcked
				// Clear NACK strictly for THIS resource type only.
				rs.NackError = ""
				rs.NackVersion = ""
				notifyNodeID = nodeID
				log.V(1).Info("Envoy ACKed xDS update",
					"streamID", id, "nodeID", nodeID, "typeURL", typeURL, "version", version)
			}
		}
	} else if req.GetErrorDetail() != nil {
		c.totalNacks++
		c.lastError = req.GetErrorDetail().GetMessage()
	}

	c.lastUpdatedAt = now
	c.mu.Unlock()

	if notifyNodeID != "" {
		c.notify(notifyNodeID)
	}
	return nil
}

func (c *ConnectionTracker) OnStreamResponse(_ context.Context, id int64, req *discoverygrpc.DiscoveryRequest, resp *discoverygrpc.DiscoveryResponse) {
	nodeID := req.GetNode().GetId()
	typeURL := resp.GetTypeUrl()
	version := resp.GetVersionInfo()
	if nodeID != "" && typeURL != "" && version != "" {
		c.mu.Lock()
		ns := c.ensureNodeLocked(nodeID)
		rs := c.ensureResourceLocked(ns, typeURL)
		rs.SentVersion = version
		if rs.AckedVersion != version && rs.State != SyncStateNacked {
			rs.State = SyncStatePending
		}
		ns.lastUpdateAt = time.Now().UTC()
		c.mu.Unlock()
	}
	log.V(1).Info("Sent xDS response", "streamID", id, "nodeID", nodeID, "version", version, "typeURL", typeURL)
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
	return RunServerWithOptions(ctx, cache, port, callbacks, nil)
}

// RunServerWithOptions starts the xDS gRPC server with optional mutual TLS (mTLS).
// When tlsCfg is non-nil and Enabled is true, invalid or missing certificates fail closed
// and never downgrade to plaintext transport.
func RunServerWithOptions(
	ctx context.Context,
	cache cachev3.SnapshotCache,
	port int,
	callbacks serverv3.Callbacks,
	tlsCfg *TLSConfig,
) error {
	var serverOpts []grpc.ServerOption
	mtlsEnabled := false
	if tlsCfg != nil && tlsCfg.Enabled {
		creds, err := LoadServerTLSCredentials(*tlsCfg)
		if err != nil {
			return fmt.Errorf("refusing to start xDS gRPC server without valid mTLS credentials: %w", err)
		}
		serverOpts = append(serverOpts, grpc.Creds(creds))
		mtlsEnabled = true
	}

	srv := serverv3.NewServer(ctx, cache, callbacks)

	grpcServer := grpc.NewServer(serverOpts...)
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

	log.Info("Starting xDS gRPC server", "port", port, "mtls", mtlsEnabled)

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
