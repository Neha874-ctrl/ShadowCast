package controller

import (
	"context"
	"fmt"
	"time"

	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"

	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
	shadowmetrics "github.com/neha874-ctrl/shadowcast/internal/metrics"
	"github.com/neha874-ctrl/shadowcast/internal/xds"
)

const (
	TargetNodeID = "shadowcast-envoy"

	ConditionReady            = "Ready"
	ConditionValid            = "Valid"
	ConditionXDSSnapshotReady = "XDSSnapshotReady"
	ConditionEnvoySynced      = "EnvoySynced"
)

// ShadowPolicyReconciler reconciles ShadowPolicy objects into a unified Envoy xDS snapshot.
type ShadowPolicyReconciler struct {
	client.Client
	Scheme        *runtime.Scheme
	SnapshotCache cachev3.SnapshotCache
	// EnvoyAdminURL optionally points to Envoy's admin endpoint (e.g. http://127.0.0.1:9901)
	// so reconciliation verifies runtime /config_dump application before marking EnvoySynced=True.
	EnvoyAdminURL string
}

// +kubebuilder:rbac:groups=traffic.shadowcast.io,resources=shadowpolicies,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=traffic.shadowcast.io,resources=shadowpolicies/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=traffic.shadowcast.io,resources=shadowpolicies/finalizers,verbs=update

// Reconcile converges Envoy's xDS snapshot to match all valid ShadowPolicy resources.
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
		logger.Info("ShadowPolicy deleted, rebuilding xDS snapshot from remaining policies", "name", req.NamespacedName)
	}

	// List all ShadowPolicy objects so updates or deletions never wipe unrelated policies.
	var policyList trafficv1alpha1.ShadowPolicyList
	if err := r.List(ctx, &policyList); err != nil {
		logger.Error(err, "Failed to list ShadowPolicies")
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		return ctrl.Result{}, err
	}

	validPolicies := make([]*trafficv1alpha1.ShadowPolicy, 0, len(policyList.Items))
	activeCount := 0
	var currentSpecErr error
	for i := range policyList.Items {
		p := &policyList.Items[i]
		if !p.DeletionTimestamp.IsZero() {
			continue
		}
		if err := xds.ValidatePolicy(p); err != nil {
			logger.Info("Skipping invalid ShadowPolicy during snapshot build",
				"name", p.Namespace+"/"+p.Name, "reason", err.Error())
			if !isDeleted && p.Namespace == currentPolicy.Namespace && p.Name == currentPolicy.Name {
				currentSpecErr = err
			}
			continue
		}
		validPolicies = append(validPolicies, p)
		if p.Spec.MirrorPercentage > 0 {
			activeCount++
		}
	}

	// Handle invalid spec on the reconciled object without overwriting healthy policies.
	if !isDeleted && currentSpecErr != nil {
		shadowmetrics.ActivePolicies.Set(float64(activeCount))
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		if err := r.setPolicyStatus(ctx, &currentPolicy, false, []metav1.Condition{
			newCondition(&currentPolicy, ConditionValid, metav1.ConditionFalse, "InvalidSpec", currentSpecErr.Error()),
			newCondition(&currentPolicy, ConditionXDSSnapshotReady, metav1.ConditionFalse, "SkippedInvalidSpec", "Policy spec failed validation"),
			newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse, "SkippedInvalidSpec", "Policy not applied to Envoy"),
			newCondition(&currentPolicy, ConditionReady, metav1.ConditionFalse, "InvalidSpec", currentSpecErr.Error()),
		}); err != nil {
			return ctrl.Result{RequeueAfter: 2 * time.Second}, err
		}
		// Do not hot-loop on invalid specs; re-reconcile happens automatically on spec update.
		return ctrl.Result{}, nil
	}

	opts := xds.DefaultSnapshotOptions()
	version := xds.ComputeSnapshotVersion(validPolicies, opts)

	snapshot, err := xds.BuildMultiPolicySnapshotWithOptions(version, validPolicies, opts)
	if err != nil {
		logger.Error(err, "Failed to build multi-policy xDS snapshot")
		shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
		if !isDeleted {
			_ = r.setPolicyStatus(ctx, &currentPolicy, false, []metav1.Condition{
				newCondition(&currentPolicy, ConditionValid, metav1.ConditionTrue, "SpecValid", "ShadowPolicy spec is valid"),
				newCondition(&currentPolicy, ConditionXDSSnapshotReady, metav1.ConditionFalse, "SnapshotBuildFailed", err.Error()),
				newCondition(&currentPolicy, ConditionReady, metav1.ConditionFalse, "SnapshotBuildFailed", err.Error()),
			})
		}
		return ctrl.Result{RequeueAfter: 3 * time.Second}, err
	}

	snapshotUpdated := false
	if r.SnapshotCache != nil {
		existing, getErr := r.SnapshotCache.GetSnapshot(TargetNodeID)
		needsUpdate := getErr != nil || existing == nil || existing.GetVersion("type.googleapis.com/envoy.config.cluster.v3.Cluster") != version
		if needsUpdate {
			if err := r.SnapshotCache.SetSnapshot(ctx, TargetNodeID, snapshot); err != nil {
				logger.Error(err, "Failed to update xDS snapshot cache", "nodeID", TargetNodeID)
				shadowmetrics.ReconcileTotal.WithLabelValues("error").Inc()
				if !isDeleted {
					_ = r.setPolicyStatus(ctx, &currentPolicy, false, []metav1.Condition{
						newCondition(&currentPolicy, ConditionXDSSnapshotReady, metav1.ConditionFalse, "SnapshotPushFailed", err.Error()),
						newCondition(&currentPolicy, ConditionReady, metav1.ConditionFalse, "SnapshotPushFailed", err.Error()),
					})
				}
				return ctrl.Result{RequeueAfter: 3 * time.Second}, err
			}
			snapshotUpdated = true
			shadowmetrics.XDSSnapshotUpdates.Inc()
			logger.Info("Updated Envoy xDS snapshot",
				"nodeID", TargetNodeID,
				"version", version,
				"validPolicies", len(validPolicies),
				"activePolicies", activeCount)
		}
	} else {
		logger.Info("Skipped xDS snapshot cache update because SnapshotCache is nil")
	}

	// Update active policy gauge to exact count (prevents drift on repeated deletes/reconciles).
	shadowmetrics.ActivePolicies.Set(float64(activeCount))

	if isDeleted {
		shadowmetrics.ReconcileTotal.WithLabelValues("success").Inc()
		return ctrl.Result{}, nil
	}

	// Optionally verify that Envoy actually applied the mirror configuration via /config_dump.
	envoyCond := newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionUnknown,
		"NotConfigured", "Envoy admin verification URL is not configured")
	requeueAfter := time.Duration(0)
	readyStatus := metav1.ConditionTrue
	readyReason := "Reconciled"
	readyMsg := fmt.Sprintf("Published xDS snapshot %s with %d valid policies", version, len(validPolicies))

	if r.EnvoyAdminURL != "" {
		rules := []xds.ExpectedMirrorRule{{
			SourceCluster:    currentPolicy.Spec.SourceService,
			TargetCluster:    currentPolicy.Spec.TargetService,
			MirrorPercentage: currentPolicy.Spec.MirrorPercentage,
		}}
		if _, verifyErr := xds.VerifyEnvoyConfig(ctx, r.EnvoyAdminURL, rules); verifyErr != nil {
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionFalse,
				"VerificationFailed", verifyErr.Error())
			readyStatus = metav1.ConditionFalse
			readyReason = "EnvoySyncPending"
			readyMsg = verifyErr.Error()
			requeueAfter = 2 * time.Second
			logger.Info("Waiting for Envoy to apply updated xDS config",
				"name", currentPolicy.Name, "version", version, "error", verifyErr.Error())
		} else {
			envoyCond = newCondition(&currentPolicy, ConditionEnvoySynced, metav1.ConditionTrue,
				"Verified", fmt.Sprintf("Verified mirror rule %s -> %s at %d%% in Envoy config_dump",
					currentPolicy.Spec.SourceService, currentPolicy.Spec.TargetService, currentPolicy.Spec.MirrorPercentage))
		}
	}

	isActive := currentPolicy.Spec.MirrorPercentage > 0 && readyStatus == metav1.ConditionTrue
	conditions := []metav1.Condition{
		newCondition(&currentPolicy, ConditionValid, metav1.ConditionTrue, "SpecValid", "ShadowPolicy spec is valid"),
		newCondition(&currentPolicy, ConditionXDSSnapshotReady, metav1.ConditionTrue, "SnapshotPublished",
			fmt.Sprintf("Snapshot %s published (updated=%t)", version, snapshotUpdated)),
		envoyCond,
		newCondition(&currentPolicy, ConditionReady, readyStatus, readyReason, readyMsg),
	}

	if err := r.setPolicyStatus(ctx, &currentPolicy, isActive, conditions); err != nil {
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
	conditions []metav1.Condition,
) error {
	changed := policy.Status.Active != active
	policy.Status.Active = active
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

// SetupWithManager sets up the controller with the Manager.
func (r *ShadowPolicyReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		For(&trafficv1alpha1.ShadowPolicy{}).
		Named("shadowpolicy").
		Complete(r)
}
