package controller

import (
	"context"
	"fmt"
	"sync"
	"time"

	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resource "github.com/envoyproxy/go-control-plane/pkg/resource/v3"

	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/source"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
	shadowmetrics "github.com/neha874-ctrl/shadowcast/internal/metrics"
	"github.com/neha874-ctrl/shadowcast/internal/xds"
)

const (
	TargetNodeID = "shadowcast-envoy"

	ConditionReady                  = "Ready"
	ConditionValid                  = "Valid"
	ConditionReconciled             = "Reconciled"
	ConditionConfigurationPublished = "ConfigurationPublished"
	ConditionEnvoySynced            = "EnvoySynced"
	ConditionSessionAttribution     = "SessionAttribution"
)

// ShadowPolicyReconciler reconciles ALL ShadowPolicy objects into one unified Envoy xDS snapshot.
type ShadowPolicyReconciler struct {
	client.Client
	Scheme        *runtime.Scheme
	SnapshotCache cachev3.SnapshotCache
	// Tracker optionally exposes real xDS stream ACK/NACK telemetry from the gRPC server.
	Tracker *xds.ConnectionTracker
	// EnvoyAdminURL optionally points to Envoy's admin endpoint (e.g. http://127.0.0.1:9901)
	// so reconciliation verifies runtime /config_dump application before marking EnvoySynced=True.
	EnvoyAdminURL string
	// MetricsFetcher optionally queries Prometheus or Envoy /stats to populate status.totalRequestsMirrored.
	MetricsFetcher shadowmetrics.MirrorStatsFetcher
	// MirrorTracker tracks monotonic per-policy mirrored counts across Envoy counter resets.
	MirrorTracker *shadowmetrics.MirrorCountTracker
	// reconcileMu serializes List -> Build -> SetSnapshot so concurrent reconciliations
	// can never overwrite a newer desired snapshot with an older List view.
	reconcileMu sync.Mutex
}

// +kubebuilder:rbac:groups=traffic.shadowcast.io,resources=shadowpolicies,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=traffic.shadowcast.io,resources=shadowpolicies/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=traffic.shadowcast.io,resources=shadowpolicies/finalizers,verbs=update

// Reconcile converges Envoy's xDS snapshot to match the complete desired state of all
// currently existing valid, non-conflicting ShadowPolicy resources.
func (r *ShadowPolicyReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	logger := logf.FromContext(ctx)

	var currentPolicy trafficv1alpha1.ShadowPolicy
	isDeleted := false
	if err := r.Get(ctx, req.NamespacedName, &currentPolicy); err != nil {
		if !errors.IsNotFound(err) {
			logger.Error(err, "Failed to fetch ShadowPolicy", "name", req.NamespacedName)
			shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
			return ctrl.Result{}, err
		}
		isDeleted = true
		logger.Info("ShadowPolicy deleted, rebuilding unified xDS snapshot from remaining policies", "name", req.NamespacedName)
	}

	// Single source of truth: serialize List -> Partition -> Build -> SetSnapshot so concurrent
	// reconciliations never overwrite a newer snapshot with a stale List result.
	// The lock is released before any status updates or Envoy admin HTTP calls.
	r.reconcileMu.Lock()
	var policyList trafficv1alpha1.ShadowPolicyList
	if err := r.List(ctx, &policyList); err != nil {
		r.reconcileMu.Unlock()
		logger.Error(err, "Failed to list ShadowPolicies")
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		return ctrl.Result{}, err
	}

	allPtrs := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policyList.Items))
	for i := range policyList.Items {
		allPtrs = append(allPtrs, &policyList.Items[i])
	}
	acceptedPolicies, invalidMap, conflictMap := xds.PartitionValidAndConflictingPolicies(allPtrs)

	activeCount := 0
	for _, p := range acceptedPolicies {
		if p.Spec.MirrorPercentage > 0 {
			activeCount++
		}
	}

	// Always keep the active policy gauge exact (no drift from .Inc()/.Dec()).
	shadowmetrics.ActivePolicies.Set(float64(activeCount))

	// Build and publish the unified snapshot for ALL accepted policies even if the current
	// reconciled object itself was invalid/conflicting (ensuring remaining valid policies stay healthy).
	opts := xds.DefaultSnapshotOptions()
	version := xds.ComputeSnapshotVersion(acceptedPolicies, opts)

	snapshot, buildErr := xds.BuildMultiPolicySnapshotWithOptions(version, acceptedPolicies, opts)
	if buildErr != nil {
		r.reconcileMu.Unlock()
		logger.Error(buildErr, "Failed to build multi-policy xDS snapshot")
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		if !isDeleted {
			_ = r.setPolicyStatus(ctx, &currentPolicy, false, "", "", false, []metav1.Condition{
				newCondition(&currentPolicy, ConditionValid, metav1.ConditionTrue, "SpecValid", "ShadowPolicy spec is valid"),
				newCondition(&currentPolicy, ConditionConfigurationPublished, metav1.ConditionFalse, "SnapshotBuildFailed", buildErr.Error()),
				newCondition(&currentPolicy, ConditionReconciled, metav1.ConditionFalse, "SnapshotBuildFailed", buildErr.Error()),
				newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse, "SnapshotBuildFailed", "Snapshot could not be generated"),
				newCondition(&currentPolicy, ConditionReady, metav1.ConditionFalse, "SnapshotBuildFailed", buildErr.Error()),
			})
		}
		return ctrl.Result{RequeueAfter: 3 * time.Second}, buildErr
	}

	snapshotUpdated := false
	if r.SnapshotCache != nil {
		existing, getErr := r.SnapshotCache.GetSnapshot(TargetNodeID)
		needsUpdate := getErr != nil || existing == nil ||
			existing.GetVersion(resource.ClusterType) != version ||
			existing.GetVersion(resource.ListenerType) != version
		if needsUpdate {
			if err := r.SnapshotCache.SetSnapshot(ctx, TargetNodeID, snapshot); err != nil {
				r.reconcileMu.Unlock()
				logger.Error(err, "Failed to publish xDS snapshot to SnapshotCache", "nodeID", TargetNodeID)
				shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
				if !isDeleted {
					_ = r.setPolicyStatus(ctx, &currentPolicy, false, "", "", false, []metav1.Condition{
						newCondition(&currentPolicy, ConditionValid, metav1.ConditionTrue, "SpecValid", "ShadowPolicy spec is valid"),
						newCondition(&currentPolicy, ConditionConfigurationPublished, metav1.ConditionFalse, "SnapshotPushFailed", err.Error()),
						newCondition(&currentPolicy, ConditionReconciled, metav1.ConditionFalse, "SnapshotPushFailed", err.Error()),
						newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse, "SnapshotPushFailed", "Snapshot could not be published"),
						newCondition(&currentPolicy, ConditionReady, metav1.ConditionFalse, "SnapshotPushFailed", err.Error()),
					})
				}
				return ctrl.Result{RequeueAfter: 3 * time.Second}, err
			}
			snapshotUpdated = true
			if r.Tracker != nil {
				r.Tracker.RecordPublishedVersion(TargetNodeID, version)
			}
			shadowmetrics.XDSSnapshotUpdates.Inc()
			logger.Info("Published unified Envoy xDS snapshot",
				"nodeID", TargetNodeID,
				"version", version,
				"acceptedPolicies", len(acceptedPolicies),
				"activePolicies", activeCount,
				"invalidPolicies", len(invalidMap),
				"conflictingPolicies", len(conflictMap))
		}
	} else {
		logger.Info("Skipped xDS snapshot cache update because SnapshotCache is nil")
	}
	r.reconcileMu.Unlock()

	if isDeleted {
		shadowmetrics.ReconcileTotal.WithLabelValues("success").Inc()
		return ctrl.Result{}, nil
	}

	currentKey := currentPolicy.Namespace + "/" + currentPolicy.Name
	if specErr, bad := invalidMap[currentKey]; bad {
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		if err := r.setPolicyStatus(ctx, &currentPolicy, false, "", "", false, []metav1.Condition{
			newCondition(&currentPolicy, ConditionValid, metav1.ConditionFalse, "InvalidSpec", specErr.Error()),
			newCondition(&currentPolicy, ConditionConfigurationPublished, metav1.ConditionFalse, "SkippedInvalidSpec", "Policy excluded from Envoy snapshot"),
			newCondition(&currentPolicy, ConditionReconciled, metav1.ConditionFalse, "InvalidSpec", specErr.Error()),
			newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse, "SkippedInvalidSpec", "Policy not applied to Envoy"),
			newCondition(&currentPolicy, ConditionReady, metav1.ConditionFalse, "InvalidSpec", specErr.Error()),
		}); err != nil {
			if errors.IsConflict(err) {
				return ctrl.Result{Requeue: true}, nil
			}
			return ctrl.Result{RequeueAfter: 2 * time.Second}, err
		}
		// Do not hot-loop on invalid specs; Kubernetes will re-reconcile on update.
		return ctrl.Result{}, nil
	}

	if conflictErr, conflicted := conflictMap[currentKey]; conflicted {
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		if err := r.setPolicyStatus(ctx, &currentPolicy, false, "", "", false, []metav1.Condition{
			newCondition(&currentPolicy, ConditionValid, metav1.ConditionFalse, "PolicyConflict", conflictErr.Error()),
			newCondition(&currentPolicy, ConditionConfigurationPublished, metav1.ConditionFalse, "SkippedConflictingPolicy", "Conflicting policy excluded to preserve existing active policy"),
			newCondition(&currentPolicy, ConditionReconciled, metav1.ConditionFalse, "PolicyConflict", conflictErr.Error()),
			newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse, "SkippedConflictingPolicy", "Conflicting policy not applied to Envoy"),
			newCondition(&currentPolicy, ConditionReady, metav1.ConditionFalse, "PolicyConflict", conflictErr.Error()),
		}); err != nil {
			if errors.IsConflict(err) {
				return ctrl.Result{Requeue: true}, nil
			}
			return ctrl.Result{RequeueAfter: 2 * time.Second}, err
		}
		return ctrl.Result{}, nil
	}

	// Distinguish (1) snapshot generated, (2) snapshot published to SnapshotCache,
	// (3) Envoy actually ACKed/NACKed the version on the xDS stream, and
	// (4) supplementary Envoy Admin API /config_dump verification.
	// Use resolved cluster names so cross-namespace and shared-target collisions verify accurately.
	resolvedClusters := xds.ResolvePolicyClusters(acceptedPolicies)
	srcCluster := currentPolicy.Spec.SourceService
	tgtCluster := currentPolicy.Spec.TargetService
	isMergedCatchAll := false
	if rc, ok := resolvedClusters[currentKey]; ok {
		srcCluster = rc.SourceCluster
		tgtCluster = rc.TargetCluster
		isMergedCatchAll = rc.MergedCatchAllRoute
	}
	statusShadowCluster := tgtCluster
	if currentPolicy.Spec.MirrorPercentage == 0 {
		// Mirror cluster is omitted from Envoy when mirrorPercentage=0.
		statusShadowCluster = ""
	}

	envoyCond := newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionUnknown,
		"AwaitingVerification", fmt.Sprintf("Snapshot %s published to cache; awaiting Envoy ACK or /config_dump verification", version))
	requeueAfter := time.Duration(0)
	readyStatus := metav1.ConditionTrue
	readyReason := "ConfigurationPublished"
	readyMsg := fmt.Sprintf("Published xDS snapshot %s (%d accepted policies)", version, len(acceptedPolicies))

	// A confirmed xDS NACK MUST ALWAYS mark EnvoySynced=False even if /config_dump still shows old config.
	if r.Tracker != nil {
		nodeConnected := r.Tracker.IsNodeConnected(TargetNodeID)
		if nack := r.Tracker.LastNackForNode(TargetNodeID); nack != "" {
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse,
				"EnvoyNack", nack)
			readyStatus = metav1.ConditionFalse
			readyReason = "EnvoyNack"
			readyMsg = nack
			requeueAfter = 3 * time.Second
		} else if r.Tracker.HasAckedVersion(TargetNodeID, version) {
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionTrue,
				"StreamAcked", fmt.Sprintf("Envoy node %s ACKed snapshot %s", TargetNodeID, version))
			readyReason = "EnvoyAcked"
			readyMsg = fmt.Sprintf("Envoy ACKed snapshot %s", version)
		} else if !nodeConnected && r.Tracker.HasNodeEverConnected(TargetNodeID) {
			// Envoy previously connected and later dropped: never report stale StreamAcked!
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse,
				"EnvoyDisconnected", fmt.Sprintf("Envoy node %s disconnected; awaiting reconnect for snapshot %s", TargetNodeID, version))
			readyStatus = metav1.ConditionFalse
			readyReason = "EnvoyDisconnected"
			readyMsg = fmt.Sprintf("Envoy node %s disconnected", TargetNodeID)
		} else if nodeConnected || r.Tracker.HasActiveStream() {
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse,
				"PendingAck", fmt.Sprintf("Waiting for Envoy node %s to ACK snapshot %s", TargetNodeID, version))
			readyStatus = metav1.ConditionFalse
			readyReason = "PendingEnvoyAck"
			readyMsg = fmt.Sprintf("Snapshot %s published; awaiting Envoy ACK", version)
			requeueAfter = 2 * time.Second
		}
	}

	if r.EnvoyAdminURL != "" && readyReason != "EnvoyNack" {
		rules := []xds.ExpectedMirrorRule{{
			SourceCluster:    srcCluster,
			TargetCluster:    tgtCluster,
			MirrorPercentage: currentPolicy.Spec.MirrorPercentage,
		}}
		if res, verifyErr := xds.VerifyEnvoyConfig(ctx, r.EnvoyAdminURL, rules); verifyErr != nil {
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse,
				"VerificationFailed", verifyErr.Error())
			readyStatus = metav1.ConditionFalse
			readyReason = "EnvoySyncPending"
			readyMsg = verifyErr.Error()
			requeueAfter = 2 * time.Second
			logger.Info("Waiting for Envoy to apply updated xDS config",
				"name", currentPolicy.Name, "version", version, "error", verifyErr.Error())
		} else if readyReason == "PendingEnvoyAck" && res.ClusterVersion != version && res.RouteVersion != version {
			// Do not let a stale /config_dump from an earlier version override PendingAck.
			logger.Info("Envoy /config_dump matched rule but version is still stale",
				"name", currentPolicy.Name, "expectedVersion", version,
				"clusterVersion", res.ClusterVersion, "routeVersion", res.RouteVersion)
		} else {
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionTrue,
				"ConfigDumpVerified", fmt.Sprintf("Verified mirror rule %s -> %s at %d%% in Envoy /config_dump",
					srcCluster, tgtCluster, currentPolicy.Spec.MirrorPercentage))
			readyStatus = metav1.ConditionTrue
			readyReason = "EnvoyVerified"
			readyMsg = fmt.Sprintf("Envoy verified snapshot %s", version)
			requeueAfter = 0
		}
	}

	attrCond := newCondition(&currentPolicy, ConditionSessionAttribution, metav1.ConditionTrue,
		"ClusterAndHeaderIsolated", fmt.Sprintf("Attributed via Envoy cluster %q and route header X-Shadow-Session-ID", statusShadowCluster))
	if currentPolicy.Spec.MirrorPercentage == 0 {
		attrCond = newCondition(&currentPolicy, ConditionSessionAttribution, metav1.ConditionTrue,
			"MirroringDisabled", "mirrorPercentage is 0; no shadow cluster is active")
	} else if isMergedCatchAll {
		attrCond = newCondition(&currentPolicy, ConditionSessionAttribution, metav1.ConditionTrue,
			"MergedCatchAllClusterIsolated",
			fmt.Sprintf("Shared catch-all route omits X-Shadow-Session-ID; attributed via dedicated Envoy cluster %q", statusShadowCluster))
	}

	isActive := currentPolicy.Spec.MirrorPercentage > 0 && readyStatus == metav1.ConditionTrue
	conditions := []metav1.Condition{
		newCondition(&currentPolicy, ConditionValid, metav1.ConditionTrue, "SpecValid", "ShadowPolicy spec is valid"),
		newCondition(&currentPolicy, ConditionConfigurationPublished, metav1.ConditionTrue, "SnapshotPublished",
			fmt.Sprintf("Snapshot %s published to SnapshotCache (updated=%t)", version, snapshotUpdated)),
		newCondition(&currentPolicy, ConditionReconciled, metav1.ConditionTrue, "Reconciled",
			fmt.Sprintf("Reconciled policy into snapshot %s", version)),
		envoyCond,
		attrCond,
		newCondition(&currentPolicy, ConditionReady, readyStatus, readyReason, readyMsg),
	}

	if err := r.setPolicyStatus(ctx, &currentPolicy, isActive, srcCluster, statusShadowCluster, isMergedCatchAll, conditions); err != nil {
		if errors.IsConflict(err) {
			return ctrl.Result{Requeue: true}, nil
		}
		logger.Error(err, "Failed to update ShadowPolicy status", "name", currentPolicy.Name)
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		return ctrl.Result{}, err
	}

	shadowmetrics.ReconcileTotal.WithLabelValues("success").Inc()
	if requeueAfter > 0 {
		return ctrl.Result{RequeueAfter: requeueAfter}, nil
	}
	return ctrl.Result{}, nil
}

func (r *ShadowPolicyReconciler) setPolicyStatus(
	ctx context.Context,
	policy *trafficv1alpha1.ShadowPolicy,
	active bool,
	resolvedSourceCluster string,
	resolvedShadowCluster string,
	mergedCatchAll bool,
	conditions []metav1.Condition,
) error {
	changed := policy.Status.Active != active ||
		policy.Status.ResolvedSourceCluster != resolvedSourceCluster ||
		policy.Status.ResolvedShadowCluster != resolvedShadowCluster ||
		policy.Status.MergedCatchAllRoute != mergedCatchAll
	policy.Status.Active = active
	policy.Status.ResolvedSourceCluster = resolvedSourceCluster
	policy.Status.ResolvedShadowCluster = resolvedShadowCluster
	policy.Status.MergedCatchAllRoute = mergedCatchAll
	for _, cond := range conditions {
		existing := meta.FindStatusCondition(policy.Status.Conditions, cond.Type)
		if existing == nil ||
			existing.Status != cond.Status ||
			existing.Reason != cond.Reason ||
			existing.Message != cond.Message ||
			existing.ObservedGeneration != cond.ObservedGeneration {
			changed = true
		}
		meta.SetStatusCondition(&policy.Status.Conditions, cond)
	}
	if !changed {
		return nil
	}
	return r.Status().Update(ctx, policy)
}

func newCondition(
	policy *trafficv1alpha1.ShadowPolicy,
	condType string,
	status metav1.ConditionStatus,
	reason, message string,
) metav1.Condition {
	return metav1.Condition{
		Type:               condType,
		Status:             status,
		ObservedGeneration: policy.Generation,
		Reason:             reason,
		Message:            message,
	}
}

// SyncMirroredCounts fetches actual mirrored-request counts from the configured telemetry
// source (Prometheus or Envoy /stats) and patches only status.totalRequestsMirrored on
// each accepted ShadowPolicy whose counter changed. Temporary fetch failures or missing
// metrics never reset existing policy counts.
func (r *ShadowPolicyReconciler) SyncMirroredCounts(ctx context.Context) error {
	if r.MetricsFetcher == nil {
		return nil
	}
	logger := logf.FromContext(ctx)

	counts, err := r.MetricsFetcher.FetchClusterMirroredCounts(ctx)
	if err != nil {
		logger.Info("Could not fetch Envoy mirrored request counts; preserving existing status values", "error", err.Error())
		return err
	}

	var policyList trafficv1alpha1.ShadowPolicyList
	if err := r.List(ctx, &policyList); err != nil {
		logger.Error(err, "Failed to list ShadowPolicies for mirror counter sync")
		return err
	}

	allPtrs := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policyList.Items))
	for i := range policyList.Items {
		allPtrs = append(allPtrs, &policyList.Items[i])
	}
	accepted, _, _ := xds.PartitionValidAndConflictingPolicies(allPtrs)
	clusterMap := xds.ResolvePolicyClusters(accepted)

	if r.MirrorTracker == nil {
		r.MirrorTracker = shadowmetrics.NewMirrorCountTracker()
	}

	activeUIDs := make(map[string]struct{}, len(accepted))
	for _, p := range accepted {
		uid := string(p.UID)
		if uid == "" {
			uid = p.Namespace + "/" + p.Name
		}
		activeUIDs[uid] = struct{}{}

		key := p.Namespace + "/" + p.Name
		names, ok := clusterMap[key]
		if !ok || names.TargetCluster == "" {
			continue
		}
		rawCount, present := counts[names.TargetCluster]
		if !present {
			// Metric temporarily missing or no traffic dispatched yet: never reset status to 0.
			continue
		}

		newTotal := r.MirrorTracker.Observe(uid, names.TargetCluster, rawCount, p.Status.TotalRequestsMirrored)
		if newTotal == p.Status.TotalRequestsMirrored {
			continue
		}

		orig := p.DeepCopy()
		p.Status.TotalRequestsMirrored = newTotal
		if err := r.Status().Patch(ctx, p, client.MergeFrom(orig)); err != nil {
			if errors.IsNotFound(err) {
				continue
			}
			if errors.IsInvalid(err) {
				// Policy status may not yet be initialized by Reconcile (e.g. newly created or recreated CR).
				// Skip this policy so one uninitialized CR never blocks counter updates for other policies.
				logger.V(1).Info("Skipped mirror counter patch for policy with uninitialized status", "name", key, "error", err.Error())
				continue
			}
			logger.Error(err, "Failed to patch ShadowPolicy totalRequestsMirrored", "name", key, "cluster", names.TargetCluster)
			return err
		}
		logger.V(1).Info("Updated ShadowPolicy totalRequestsMirrored", "name", key, "cluster", names.TargetCluster, "total", newTotal)
	}

	r.MirrorTracker.Prune(activeUIDs)
	return nil
}

// MirrorStatsSyncer periodically calls SyncMirroredCounts under manager lifecycle control.
type MirrorStatsSyncer struct {
	Reconciler *ShadowPolicyReconciler
	Interval   time.Duration
}

// NeedLeaderElection ensures only the active leader updates ShadowPolicy status counters.
func (s *MirrorStatsSyncer) NeedLeaderElection() bool {
	return true
}

// Start runs the periodic mirror-counter sync loop with exponential backoff on
// transient Prometheus outages until ctx is canceled.
func (s *MirrorStatsSyncer) Start(ctx context.Context) error {
	baseInterval := s.Interval
	if baseInterval <= 0 {
		baseInterval = 15 * time.Second
	}
	maxBackoff := 2 * time.Minute
	if maxBackoff < baseInterval {
		maxBackoff = baseInterval
	}
	logger := logf.FromContext(ctx).WithName("mirror-stats-syncer")
	logger.Info("Starting mirrored request counter syncer", "interval", baseInterval.String(), "maxBackoff", maxBackoff.String())

	delay := baseInterval
	consecutiveErrors := 0
	timer := time.NewTimer(delay)
	defer timer.Stop()

	for {
		select {
		case <-ctx.Done():
			logger.Info("Stopping mirrored request counter syncer")
			return nil
		case <-timer.C:
			if err := s.Reconciler.SyncMirroredCounts(ctx); err != nil {
				consecutiveErrors++
				delay = min(baseInterval*time.Duration(1<<min(consecutiveErrors, 4)), maxBackoff)
				logger.Info("Mirror stats sync failed; backing off retry",
					"consecutiveErrors", consecutiveErrors,
					"nextRetry", delay.String(),
					"error", err.Error())
			} else {
				if consecutiveErrors > 0 {
					logger.Info("Mirror stats sync recovered", "previousConsecutiveErrors", consecutiveErrors)
				}
				consecutiveErrors = 0
				delay = baseInterval
			}
			timer.Reset(delay)
		}
	}
}

// XDSEventBridge translates asynchronous xDS ACK/NACK/connect/disconnect events into
// controller-runtime GenericEvents so ShadowPolicy statuses converge immediately without polling.
type XDSEventBridge struct {
	Client   client.Client
	Tracker  *xds.ConnectionTracker
	EventCh  chan event.GenericEvent
	notifyCh chan struct{}
}

// NewXDSEventBridge creates a non-blocking, coalescing bridge for tracker events.
func NewXDSEventBridge(cl client.Client, tracker *xds.ConnectionTracker) *XDSEventBridge {
	b := &XDSEventBridge{
		Client:   cl,
		Tracker:  tracker,
		EventCh:  make(chan event.GenericEvent, 64),
		notifyCh: make(chan struct{}, 1),
	}
	if tracker != nil {
		tracker.SetOnChange(func(_ string) {
			select {
			case b.notifyCh <- struct{}{}:
			default:
			}
		})
	}
	return b
}

// Start drains coalesced tracker notifications and enqueues all ShadowPolicy CRs for reconciliation.
func (b *XDSEventBridge) Start(ctx context.Context) error {
	logger := logf.FromContext(ctx).WithName("xds-event-bridge")
	logger.Info("Starting xDS ACK event bridge")
	for {
		select {
		case <-ctx.Done():
			logger.Info("Stopping xDS ACK event bridge")
			return nil
		case <-b.notifyCh:
			var list trafficv1alpha1.ShadowPolicyList
			if err := b.Client.List(ctx, &list); err != nil {
				logger.Info("Failed to list ShadowPolicies for xDS event enqueue", "error", err.Error())
				continue
			}
			for i := range list.Items {
				p := list.Items[i].DeepCopy()
				select {
				case b.EventCh <- event.GenericEvent{Object: p}:
				default:
				}
			}
		}
	}
}

// SetupWithManager sets up the controller with the Manager and optional ACK event source.
func (r *ShadowPolicyReconciler) SetupWithManager(mgr ctrl.Manager) error {
	bldr := ctrl.NewControllerManagedBy(mgr).
		For(&trafficv1alpha1.ShadowPolicy{}).
		Named("shadowpolicy")
	if r.Tracker != nil {
		bridge := NewXDSEventBridge(mgr.GetClient(), r.Tracker)
		if err := mgr.Add(bridge); err != nil {
			return err
		}
		bldr = bldr.WatchesRawSource(source.Channel(bridge.EventCh, &handler.EnqueueRequestForObject{}))
	}
	return bldr.Complete(r)
}
