/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"time"

	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	listener "github.com/envoyproxy/go-control-plane/envoy/config/listener/v3"
	hcm "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/network/http_connection_manager/v3"
	discoverygrpc "github.com/envoyproxy/go-control-plane/envoy/service/discovery/v3"
	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resource "github.com/envoyproxy/go-control-plane/pkg/resource/v3"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
	shadowmetrics "github.com/neha874-ctrl/shadowcast/internal/metrics"
	"github.com/neha874-ctrl/shadowcast/internal/xds"
)

type fakeMirrorFetcher struct {
	mu     sync.Mutex
	counts map[string]int64
	err    error
}

func (f *fakeMirrorFetcher) FetchClusterMirroredCounts(_ context.Context) (map[string]int64, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.err != nil {
		return nil, f.err
	}
	cp := make(map[string]int64, len(f.counts))
	for k, v := range f.counts {
		cp[k] = v
	}
	return cp, nil
}

func (f *fakeMirrorFetcher) set(counts map[string]int64, err error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.counts = counts
	f.err = err
}

func mirrorPercentFor(snap cachev3.ResourceSnapshot, sourceCluster, targetCluster string) (uint32, bool) {
	lisRes, ok := snap.GetResources(resource.ListenerType)["ingress_listener"]
	if !ok {
		return 0, false
	}
	lis := lisRes.(*listener.Listener)
	var hcmCfg hcm.HttpConnectionManager
	if err := lis.FilterChains[0].Filters[0].GetTypedConfig().UnmarshalTo(&hcmCfg); err != nil {
		return 0, false
	}
	rc := hcmCfg.GetRouteConfig()
	if rc == nil {
		return 0, false
	}
	for _, vh := range rc.VirtualHosts {
		for _, r := range vh.Routes {
			act := r.GetRoute()
			if act == nil || act.GetCluster() != sourceCluster {
				continue
			}
			for _, mp := range act.GetRequestMirrorPolicies() {
				if mp.GetCluster() == targetCluster {
					return mp.GetRuntimeFraction().GetDefaultValue().GetNumerator(), true
				}
			}
		}
	}
	return 0, false
}

var _ = Describe("ShadowPolicy Controller", func() {
	Context("Complete multi-policy dynamic xDS lifecycle (Cases A-F)", func() {
		ctx := context.Background()

		cleanup := func(names ...types.NamespacedName) {
			for _, nn := range names {
				p := &trafficv1alpha1.ShadowPolicy{}
				if err := k8sClient.Get(ctx, nn, p); err == nil {
					Expect(k8sClient.Delete(ctx, p)).To(Succeed())
				}
			}
		}

		It("should maintain A -> A+B -> A(40%)+B(50%) -> B only -> safe zero-cluster baseline, and isolate conflicts", func() {
			nnPay := types.NamespacedName{Name: "payment-pol", Namespace: "default"}
			nnOrd := types.NamespacedName{Name: "order-pol", Namespace: "default"}
			nnDup := types.NamespacedName{Name: "payment-pol-conflict", Namespace: "default"}
			defer cleanup(nnPay, nnOrd, nnDup)

			snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
			tracker := xds.NewConnectionTracker()
			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: snapshotCache,
				Tracker:       tracker,
			}

			// Case A: Create payment policy (20%)
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnPay.Name, Namespace: nnPay.Namespace},
				Spec: trafficv1alpha1.ShadowPolicySpec{
					SourceService:    "payment-primary",
					TargetService:    "payment-shadow",
					MirrorPercentage: 20,
				},
			})).To(Succeed())

			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnPay})
			Expect(err).NotTo(HaveOccurred())

			snap, err := snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("payment-primary"))
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("payment-shadow"))
			pct, found := mirrorPercentFor(snap, "payment-primary", "payment-shadow")
			Expect(found).To(BeTrue())
			Expect(pct).To(Equal(uint32(20)))

			var fetchedPay trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nnPay, &fetchedPay)).To(Succeed())
			Expect(meta.IsStatusConditionTrue(fetchedPay.Status.Conditions, ConditionValid)).To(BeTrue())
			Expect(meta.IsStatusConditionTrue(fetchedPay.Status.Conditions, ConditionConfigurationPublished)).To(BeTrue())
			Expect(meta.IsStatusConditionTrue(fetchedPay.Status.Conditions, ConditionReconciled)).To(BeTrue())

			// Case B: Create order policy (50%) -> payment MUST remain!
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnOrd.Name, Namespace: nnOrd.Namespace},
				Spec: trafficv1alpha1.ShadowPolicySpec{
					SourceService:    "order-primary",
					TargetService:    "order-shadow",
					MirrorPercentage: 50,
				},
			})).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnOrd})
			Expect(err).NotTo(HaveOccurred())

			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			for _, c := range []string{"payment-primary", "payment-shadow", "order-primary", "order-shadow"} {
				Expect(snap.GetResources(resource.ClusterType)).To(HaveKey(c))
			}
			pct, found = mirrorPercentFor(snap, "payment-primary", "payment-shadow")
			Expect(found).To(BeTrue())
			Expect(pct).To(Equal(uint32(20)))
			pct, found = mirrorPercentFor(snap, "order-primary", "order-shadow")
			Expect(found).To(BeTrue())
			Expect(pct).To(Equal(uint32(50)))

			// Case C: Update payment policy 20% -> 40%; order MUST stay 50%
			Expect(k8sClient.Get(ctx, nnPay, &fetchedPay)).To(Succeed())
			fetchedPay.Spec.MirrorPercentage = 40
			Expect(k8sClient.Update(ctx, &fetchedPay)).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnPay})
			Expect(err).NotTo(HaveOccurred())

			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			pct, _ = mirrorPercentFor(snap, "payment-primary", "payment-shadow")
			Expect(pct).To(Equal(uint32(40)))
			pct, _ = mirrorPercentFor(snap, "order-primary", "order-shadow")
			Expect(pct).To(Equal(uint32(50)))

			// Case F: Conflicting duplicate policy MUST be marked invalid while existing payment-pol stays active!
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnDup.Name, Namespace: nnDup.Namespace},
				Spec: trafficv1alpha1.ShadowPolicySpec{
					SourceService:    "payment-primary",
					TargetService:    "payment-shadow",
					MirrorPercentage: 90,
				},
			})).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnDup})
			Expect(err).NotTo(HaveOccurred())

			var dupFetched trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nnDup, &dupFetched)).To(Succeed())
			Expect(dupFetched.Status.Active).To(BeFalse())
			Expect(meta.IsStatusConditionFalse(dupFetched.Status.Conditions, ConditionValid)).To(BeTrue())
			Expect(meta.FindStatusCondition(dupFetched.Status.Conditions, ConditionValid).Reason).To(Equal("PolicyConflict"))

			// Confirm the existing payment-pol (40%) was NOT hijacked by payment-dup (90%)
			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			pct, _ = mirrorPercentFor(snap, "payment-primary", "payment-shadow")
			Expect(pct).To(Equal(uint32(40)))

			Expect(k8sClient.Delete(ctx, &dupFetched)).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnDup})
			Expect(err).NotTo(HaveOccurred())

			// Case D: Delete payment policy -> order remains intact, payment removed
			Expect(k8sClient.Get(ctx, nnPay, &fetchedPay)).To(Succeed())
			Expect(k8sClient.Delete(ctx, &fetchedPay)).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnPay})
			Expect(err).NotTo(HaveOccurred())

			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).NotTo(HaveKey("payment-primary"))
			Expect(snap.GetResources(resource.ClusterType)).NotTo(HaveKey("payment-shadow"))
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("order-primary"))
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("order-shadow"))

			// Case E: Delete order policy (all policies gone) -> zero-cluster safe baseline!
			var fetchedOrd trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nnOrd, &fetchedOrd)).To(Succeed())
			Expect(k8sClient.Delete(ctx, &fetchedOrd)).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnOrd})
			Expect(err).NotTo(HaveOccurred())

			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).To(BeEmpty())

			// Verify stream ACK tracking distinguishes PendingAck vs StreamAcked
			_ = tracker.OnStreamOpen(ctx, 1, resource.ClusterType)
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnOrd.Name, Namespace: nnOrd.Namespace},
				Spec: trafficv1alpha1.ShadowPolicySpec{
					SourceService:    "order-primary",
					TargetService:    "order-shadow",
					MirrorPercentage: 30,
				},
			})).To(Succeed())
			res, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnOrd})
			Expect(err).NotTo(HaveOccurred())
			Expect(res.RequeueAfter).To(BeNumerically(">", 0))
			Expect(k8sClient.Get(ctx, nnOrd, &fetchedOrd)).To(Succeed())
			Expect(meta.FindStatusCondition(fetchedOrd.Status.Conditions, ConditionEnvoySynced).Reason).To(Equal("PendingAck"))

			snap, _ = snapshotCache.GetSnapshot(TargetNodeID)
			ver := snap.GetVersion(resource.ClusterType)
			_ = tracker.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{Node: &core.Node{Id: TargetNodeID}, TypeUrl: resource.ClusterType, VersionInfo: ver})
			_ = tracker.OnStreamRequest(1, &discoverygrpc.DiscoveryRequest{Node: &core.Node{Id: TargetNodeID}, TypeUrl: resource.ListenerType, VersionInfo: ver})

			res, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnOrd})
			Expect(err).NotTo(HaveOccurred())
			Expect(res.RequeueAfter).To(BeZero())
			Expect(k8sClient.Get(ctx, nnOrd, &fetchedOrd)).To(Succeed())
			Expect(meta.FindStatusCondition(fetchedOrd.Status.Conditions, ConditionEnvoySynced).Reason).To(Equal("StreamAcked"))
		})

		It("should verify Envoy /config_dump before marking ConfigDumpVerified", func() {
			nn := types.NamespacedName{Name: "test-verify", Namespace: "default"}
			defer cleanup(nn)

			var envoyPct atomic.Int32
			envoyPct.Store(10)
			mockEnvoy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				payload := map[string]any{
					"configs": []map[string]any{
						{
							"@type": "type.googleapis.com/envoy.admin.v3.ClustersConfigDump",
							"dynamic_active_clusters": []map[string]any{
								{"version_info": "v-1", "cluster": map[string]any{"name": "svc-a"}},
								{"version_info": "v-1", "cluster": map[string]any{"name": "svc-b"}},
							},
						},
						{
							"@type": "type.googleapis.com/envoy.admin.v3.ListenersConfigDump",
							"dynamic_listeners": []map[string]any{
								{
									"active_state": map[string]any{
										"version_info": "v-1",
										"listener": map[string]any{
											"filter_chains": []map[string]any{
												{
													"filters": []map[string]any{
														{
															"typed_config": map[string]any{
																"route_config": map[string]any{
																	"virtual_hosts": []map[string]any{
																		{
																			"routes": []map[string]any{
																				{
																					"route": map[string]any{
																						"cluster": "svc-a",
																						"request_mirror_policies": []map[string]any{
																							{
																								"cluster": "svc-b",
																								"runtime_fraction": map[string]any{
																									"default_value": map[string]any{"numerator": envoyPct.Load()},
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
				_ = json.NewEncoder(w).Encode(payload)
			}))
			defer mockEnvoy.Close()

			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn.Name, Namespace: nn.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "svc-a", TargetService: "svc-b", MirrorPercentage: 10},
			})).To(Succeed())

			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil),
				EnvoyAdminURL: mockEnvoy.URL,
			}

			res, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(res.RequeueAfter).To(BeZero())

			var updated trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nn, &updated)).To(Succeed())
			Expect(meta.FindStatusCondition(updated.Status.Conditions, ConditionEnvoySynced).Reason).To(Equal("ConfigDumpVerified"))
			Expect(updated.Status.Active).To(BeTrue())

			// Drift: spec moves to 50%, Envoy still reports 10% -> must requeue and mark EnvoySynced=False
			updated.Spec.MirrorPercentage = 50
			Expect(k8sClient.Update(ctx, &updated)).To(Succeed())
			res, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(res.RequeueAfter).To(BeNumerically(">", 0))
			Expect(k8sClient.Get(ctx, nn, &updated)).To(Succeed())
			Expect(meta.IsStatusConditionFalse(updated.Status.Conditions, ConditionEnvoySynced)).To(BeTrue())
			Expect(updated.Status.Active).To(BeFalse())
		})

		It("should serialize concurrent reconciliations and preserve last good snapshot on invalid build", func() {
			nnA := types.NamespacedName{Name: "conc-a", Namespace: "default"}
			nnB := types.NamespacedName{Name: "conc-b", Namespace: "default"}
			defer cleanup(nnA, nnB)

			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnA.Name, Namespace: nnA.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "svc-conc-a", TargetService: "shadow-conc-a", MirrorPercentage: 15},
			})).To(Succeed())
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnB.Name, Namespace: nnB.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "svc-conc-b", TargetService: "shadow-conc-b", MirrorPercentage: 35},
			})).To(Succeed())

			snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: snapshotCache,
			}

			var wg sync.WaitGroup
			for i := 0; i < 6; i++ {
				target := nnA
				if i%2 == 1 {
					target = nnB
				}
				wg.Add(1)
				go func(nn types.NamespacedName) {
					defer wg.Done()
					_, _ = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
				}(target)
			}
			wg.Wait()

			snap, err := snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			for _, want := range []string{"svc-conc-a", "shadow-conc-a", "svc-conc-b", "shadow-conc-b"} {
				Expect(snap.GetResources(resource.ClusterType)).To(HaveKey(want))
			}

			// Verify BuildMultiPolicySnapshotWithOptions rejects invalid policies without corrupting cache
			prevVersion := snap.GetVersion(resource.ClusterType)
			_, err = xds.BuildMultiPolicySnapshotWithOptions("bad-ver", []*trafficv1alpha1.ShadowPolicy{
				{Spec: trafficv1alpha1.ShadowPolicySpec{SourceService: "", TargetService: "x", MirrorPercentage: 150}},
			}, xds.DefaultSnapshotOptions())
			Expect(err).To(HaveOccurred())
			snapAfter, err := snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snapAfter.GetVersion(resource.ClusterType)).To(Equal(prevVersion))
		})

		It("should populate independent totalRequestsMirrored counters, preserve unrelated status fields, and survive failures/resets", func() {
			nnA := types.NamespacedName{Name: "count-a", Namespace: "default"}
			nnB := types.NamespacedName{Name: "count-b", Namespace: "default"}
			defer cleanup(nnA, nnB)

			// Both policies share the SAME sourceService with DISTINCT shadow targets
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnA.Name, Namespace: nnA.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "shared-src", TargetService: "shadow-count-a", MirrorPercentage: 25},
			})).To(Succeed())
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnB.Name, Namespace: nnB.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "shared-src", TargetService: "shadow-count-b", MirrorPercentage: 50},
			})).To(Succeed())

			fetcher := &fakeMirrorFetcher{
				counts: map[string]int64{
					"shared-src":     999, // primary count must NEVER be used!
					"shadow-count-a": 12,
					"shadow-count-b": 34,
				},
			}
			reconciler := &ShadowPolicyReconciler{
				Client:         k8sClient,
				Scheme:         k8sClient.Scheme(),
				SnapshotCache:  cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil),
				MetricsFetcher: fetcher,
				MirrorTracker:  shadowmetrics.NewMirrorCountTracker(),
			}

			// Reconcile both policies so Active=True and Conditions are set
			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnA})
			Expect(err).NotTo(HaveOccurred())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnB})
			Expect(err).NotTo(HaveOccurred())

			// First sync populates each policy's independent target counter
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())
			var pA, pB trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnB, &pB)).To(Succeed())
			Expect(pA.Status.TotalRequestsMirrored).To(Equal(int64(12)))
			Expect(pB.Status.TotalRequestsMirrored).To(Equal(int64(34)))
			// Unrelated status fields must remain intact
			Expect(pA.Status.Active).To(BeTrue())
			Expect(meta.IsStatusConditionTrue(pA.Status.Conditions, ConditionReady)).To(BeTrue())

			// Unchanged counts must NOT trigger another API write (ResourceVersion unchanged)
			rvA := pA.ResourceVersion
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(pA.ResourceVersion).To(Equal(rvA))

			// Temporary Prometheus failure must NOT reset counts to zero
			fetcher.set(nil, errors.New("prometheus unavailable"))
			Expect(reconciler.SyncMirroredCounts(ctx)).To(HaveOccurred())
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(pA.Status.TotalRequestsMirrored).To(Equal(int64(12)))

			// Missing metric for policy A must preserve A's count while updating B
			fetcher.set(map[string]int64{"shadow-count-b": 40}, nil)
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnB, &pB)).To(Succeed())
			Expect(pA.Status.TotalRequestsMirrored).To(Equal(int64(12)))
			Expect(pB.Status.TotalRequestsMirrored).To(Equal(int64(40)))

			// Envoy counter reset for shadow-count-b (40 -> 5 => 45)
			fetcher.set(map[string]int64{"shadow-count-a": 15, "shadow-count-b": 5}, nil)
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnB, &pB)).To(Succeed())
			Expect(pA.Status.TotalRequestsMirrored).To(Equal(int64(15)))
			Expect(pB.Status.TotalRequestsMirrored).To(Equal(int64(45)))

			// Deleting policy A must not affect policy B
			Expect(k8sClient.Delete(ctx, &pA)).To(Succeed())
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnB, &pB)).To(Succeed())
			Expect(pB.Status.TotalRequestsMirrored).To(Equal(int64(45)))

			// MirrorStatsSyncer stops cleanly on context cancel
			syncCtx, syncCancel := context.WithCancel(ctx)
			done := make(chan error, 1)
			go func() {
				done <- (&MirrorStatsSyncer{Reconciler: reconciler, Interval: 50 * time.Millisecond}).Start(syncCtx)
			}()
			syncCancel()
			Eventually(done, 2*time.Second).Should(Receive(BeNil()))
		})

		It("should isolate mirrored request counts when two policies share the same targetService", func() {
			nnA := types.NamespacedName{Name: "shared-tgt-a", Namespace: "default"}
			nnB := types.NamespacedName{Name: "shared-tgt-b", Namespace: "default"}
			defer cleanup(nnA, nnB)

			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnA.Name, Namespace: nnA.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "src-shared-a", TargetService: "shared-diferencia", MirrorPercentage: 20},
			})).To(Succeed())
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnB.Name, Namespace: nnB.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "src-shared-b", TargetService: "shared-diferencia", MirrorPercentage: 30},
			})).To(Succeed())

			fetcher := &fakeMirrorFetcher{
				counts: map[string]int64{
					"shared-diferencia--default-shared-tgt-a": 7,
					"shared-diferencia--default-shared-tgt-b": 42,
				},
			}
			reconciler := &ShadowPolicyReconciler{
				Client:         k8sClient,
				Scheme:         k8sClient.Scheme(),
				SnapshotCache:  cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil),
				MetricsFetcher: fetcher,
				MirrorTracker:  shadowmetrics.NewMirrorCountTracker(),
			}

			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnA})
			Expect(err).NotTo(HaveOccurred())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnB})
			Expect(err).NotTo(HaveOccurred())
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())

			var pA, pB trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnB, &pB)).To(Succeed())
			Expect(pA.Status.TotalRequestsMirrored).To(Equal(int64(7)))
			Expect(pB.Status.TotalRequestsMirrored).To(Equal(int64(42)))

			// Delete and recreate policy A -> new UID starts clean, policy B unaffected
			// Even before policy A is reconciled (status.active unset), SyncMirroredCounts must NOT abort policy B!
			Expect(k8sClient.Delete(ctx, &pA)).To(Succeed())
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnA.Name, Namespace: nnA.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "src-shared-a", TargetService: "shared-diferencia", MirrorPercentage: 20},
			})).To(Succeed())
			fetcher.set(map[string]int64{
				"shared-diferencia--default-shared-tgt-a": 2,
				"shared-diferencia--default-shared-tgt-b": 50,
			}, nil)
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnB, &pB)).To(Succeed())
			Expect(pB.Status.TotalRequestsMirrored).To(Equal(int64(50)))

			// Once policy A is reconciled, it receives its own independent clean counter (2)
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnA})
			Expect(err).NotTo(HaveOccurred())
			Expect(reconciler.SyncMirroredCounts(ctx)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(k8sClient.Get(ctx, nnB, &pB)).To(Succeed())
			Expect(pA.Status.TotalRequestsMirrored).To(Equal(int64(2)))
			Expect(pB.Status.TotalRequestsMirrored).To(Equal(int64(50)))
			// Canonical operator-owned cluster identities must match Envoy snapshot exactly
			Expect(pA.Status.ResolvedSourceCluster).To(Equal("src-shared-a"))
			Expect(pA.Status.ResolvedShadowCluster).To(Equal("shared-diferencia--default-shared-tgt-a"))
			Expect(pA.Status.MergedCatchAllRoute).To(BeFalse())
			Expect(meta.FindStatusCondition(pA.Status.Conditions, ConditionSessionAttribution).Reason).To(Equal("ClusterAndHeaderIsolated"))
			Expect(pB.Status.ResolvedShadowCluster).To(Equal("shared-diferencia--default-shared-tgt-b"))

			// Setting mirrorPercentage=0 clears status.resolvedShadowCluster
			pA.Spec.MirrorPercentage = 0
			Expect(k8sClient.Update(ctx, &pA)).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnA})
			Expect(err).NotTo(HaveOccurred())
			Expect(k8sClient.Get(ctx, nnA, &pA)).To(Succeed())
			Expect(pA.Status.ResolvedShadowCluster).To(BeEmpty())
			Expect(meta.FindStatusCondition(pA.Status.Conditions, ConditionSessionAttribution).Reason).To(Equal("MirroringDisabled"))
		})

		It("should mark merged catch-all policies transparently on status without misattribution", func() {
			nn1 := types.NamespacedName{Name: "merged-ca-1", Namespace: "default"}
			nn2 := types.NamespacedName{Name: "merged-ca-2", Namespace: "default"}
			defer cleanup(nn1, nn2)

			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn1.Name, Namespace: nn1.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "merged-src", TargetService: "merged-tgt-1", MirrorPercentage: 15},
			})).To(Succeed())
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn2.Name, Namespace: nn2.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "merged-src", TargetService: "merged-tgt-2", MirrorPercentage: 25},
			})).To(Succeed())

			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil),
			}
			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn1})
			Expect(err).NotTo(HaveOccurred())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn2})
			Expect(err).NotTo(HaveOccurred())

			var p1, p2 trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nn1, &p1)).To(Succeed())
			Expect(k8sClient.Get(ctx, nn2, &p2)).To(Succeed())
			Expect(p1.Status.MergedCatchAllRoute).To(BeTrue())
			Expect(p2.Status.MergedCatchAllRoute).To(BeTrue())
			Expect(p1.Status.ResolvedShadowCluster).To(Equal("merged-tgt-1"))
			Expect(p2.Status.ResolvedShadowCluster).To(Equal("merged-tgt-2"))
			Expect(meta.FindStatusCondition(p1.Status.Conditions, ConditionSessionAttribution).Reason).To(Equal("MergedCatchAllClusterIsolated"))
			Expect(meta.FindStatusCondition(p2.Status.Conditions, ConditionSessionAttribution).Reason).To(Equal("MergedCatchAllClusterIsolated"))
		})

		It("should update EnvoySynced asynchronously via XDSEventBridge on ACK, NACK, disconnect, and reconnect", func() {
			nn := types.NamespacedName{Name: "ack-bridge-pol", Namespace: "default"}
			defer cleanup(nn)

			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn.Name, Namespace: nn.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "ack-src", TargetService: "ack-tgt", MirrorPercentage: 25},
			})).To(Succeed())

			snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
			tracker := xds.NewConnectionTracker()
			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: snapshotCache,
				Tracker:       tracker,
			}

			// Start XDSEventBridge (same wiring as SetupWithManager)
			bridge := NewXDSEventBridge(k8sClient, tracker)
			bCtx, bCancel := context.WithCancel(ctx)
			defer bCancel()
			go func() {
				_ = bridge.Start(bCtx)
			}()

			// Initial reconcile before Envoy connects -> Unknown (AwaitingVerification)
			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			var fetched trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nn, &fetched)).To(Succeed())
			Expect(meta.FindStatusCondition(fetched.Status.Conditions, ConditionEnvoySynced).Status).To(Equal(metav1.ConditionUnknown))

			snap, err := snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			ver := snap.GetVersion(resource.ClusterType)

			// Envoy connects and ACKs CDS + LDS -> XDSEventBridge must emit GenericEvent!
			_ = tracker.OnStreamOpen(ctx, 10, resource.ClusterType)
			_ = tracker.OnStreamRequest(10, &discoverygrpc.DiscoveryRequest{Node: &core.Node{Id: TargetNodeID}, TypeUrl: resource.ClusterType, VersionInfo: ver})
			_ = tracker.OnStreamRequest(10, &discoverygrpc.DiscoveryRequest{Node: &core.Node{Id: TargetNodeID}, TypeUrl: resource.ListenerType, VersionInfo: ver})
			Eventually(bridge.EventCh, 2*time.Second).Should(Receive())

			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(k8sClient.Get(ctx, nn, &fetched)).To(Succeed())
			Expect(meta.FindStatusCondition(fetched.Status.Conditions, ConditionEnvoySynced).Status).To(Equal(metav1.ConditionTrue))
			Expect(meta.FindStatusCondition(fetched.Status.Conditions, ConditionEnvoySynced).Reason).To(Equal("StreamAcked"))

			// Envoy disconnects -> must NOT stay stale True(StreamAcked); flips to False(EnvoyDisconnected)
			tracker.OnStreamClosed(10, &core.Node{Id: TargetNodeID})
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(k8sClient.Get(ctx, nn, &fetched)).To(Succeed())
			Expect(meta.FindStatusCondition(fetched.Status.Conditions, ConditionEnvoySynced).Status).To(Equal(metav1.ConditionFalse))
			Expect(meta.FindStatusCondition(fetched.Status.Conditions, ConditionEnvoySynced).Reason).To(Equal("EnvoyDisconnected"))

			// Envoy reconnects and ACKs -> recovers to True(StreamAcked)
			_ = tracker.OnStreamOpen(ctx, 11, resource.ClusterType)
			_ = tracker.OnStreamRequest(11, &discoverygrpc.DiscoveryRequest{Node: &core.Node{Id: TargetNodeID}, TypeUrl: resource.ClusterType, VersionInfo: ver})
			_ = tracker.OnStreamRequest(11, &discoverygrpc.DiscoveryRequest{Node: &core.Node{Id: TargetNodeID}, TypeUrl: resource.ListenerType, VersionInfo: ver})
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(k8sClient.Get(ctx, nn, &fetched)).To(Succeed())
			Expect(meta.FindStatusCondition(fetched.Status.Conditions, ConditionEnvoySynced).Status).To(Equal(metav1.ConditionTrue))
			Expect(meta.FindStatusCondition(fetched.Status.Conditions, ConditionEnvoySynced).Reason).To(Equal("StreamAcked"))
		})

		It("should recover automatically in MirrorStatsSyncer after transient Prometheus failures", func() {
			nn := types.NamespacedName{Name: "syncer-recover", Namespace: "default"}
			defer cleanup(nn)

			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn.Name, Namespace: nn.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "rec-src", TargetService: "rec-tgt", MirrorPercentage: 10},
			})).To(Succeed())

			fetcher := &fakeMirrorFetcher{err: errors.New("connection refused")}
			reconciler := &ShadowPolicyReconciler{
				Client:         k8sClient,
				Scheme:         k8sClient.Scheme(),
				SnapshotCache:  cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil),
				MetricsFetcher: fetcher,
				MirrorTracker:  shadowmetrics.NewMirrorCountTracker(),
			}
			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())

			syncCtx, syncCancel := context.WithCancel(ctx)
			defer syncCancel()
			go func() {
				_ = (&MirrorStatsSyncer{Reconciler: reconciler, Interval: 20 * time.Millisecond}).Start(syncCtx)
			}()

			// Outage survives without crashing, then Prometheus returns healthy count 17
			time.Sleep(50 * time.Millisecond)
			fetcher.set(map[string]int64{"rec-tgt": 17}, nil)

			Eventually(func() int64 {
				var p trafficv1alpha1.ShadowPolicy
				if err := k8sClient.Get(ctx, nn, &p); err != nil {
					return 0
				}
				return p.Status.TotalRequestsMirrored
			}, 3*time.Second, 20*time.Millisecond).Should(Equal(int64(17)))
		})

		It("should fall back to a zero-cluster baseline when all policies are invalid or invalidated", func() {
			nnInvalid := types.NamespacedName{Name: "all-invalid-1", Namespace: "default"}
			nnDrop := types.NamespacedName{Name: "becomes-invalid", Namespace: "default"}
			defer cleanup(nnInvalid, nnDrop)

			// Scenario 2: Only invalid policy exists (URL scheme in sourceService passes CRD MinLength=1)
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnInvalid.Name, Namespace: nnInvalid.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "http://bad-svc", TargetService: "bad-tgt", MirrorPercentage: 10},
			})).To(Succeed())

			snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: snapshotCache,
			}

			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnInvalid})
			Expect(err).NotTo(HaveOccurred())

			snap, err := snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).To(BeEmpty())

			var fetched trafficv1alpha1.ShadowPolicy
			Expect(k8sClient.Get(ctx, nnInvalid, &fetched)).To(Succeed())
			Expect(fetched.Status.Active).To(BeFalse())
			Expect(meta.IsStatusConditionFalse(fetched.Status.Conditions, ConditionValid)).To(BeTrue())
			Expect(meta.IsStatusConditionFalse(fetched.Status.Conditions, ConditionReady)).To(BeTrue())

			// Scenario 4: Previously valid policy becomes invalid -> falls back to clean zero-cluster baseline
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nnDrop.Name, Namespace: nnDrop.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "good-src", TargetService: "good-tgt", MirrorPercentage: 25},
			})).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnDrop})
			Expect(err).NotTo(HaveOccurred())
			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("good-src"))

			Expect(k8sClient.Get(ctx, nnDrop, &fetched)).To(Succeed())
			fetched.Spec.SourceService = "http://invalidated-src"
			Expect(k8sClient.Update(ctx, &fetched)).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nnDrop})
			Expect(err).NotTo(HaveOccurred())

			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).To(BeEmpty())
			Expect(snap.GetResources(resource.ClusterType)).NotTo(HaveKey("order-service"))
			Expect(snap.GetResources(resource.ClusterType)).NotTo(HaveKey("diferencia-service"))

			Expect(k8sClient.Get(ctx, nnDrop, &fetched)).To(Succeed())
			Expect(fetched.Status.Active).To(BeFalse())
			Expect(meta.IsStatusConditionFalse(fetched.Status.Conditions, ConditionValid)).To(BeTrue())
		})
	})
})
