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
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"

	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	route "github.com/envoyproxy/go-control-plane/envoy/config/route/v3"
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
	"github.com/neha874-ctrl/shadowcast/internal/xds"
)

func mirrorPercentFor(snap cachev3.ResourceSnapshot, sourceCluster, targetCluster string) (uint32, bool) {
	rcRes, ok := snap.GetResources(resource.RouteType)["local_route"]
	if !ok {
		return 0, false
	}
	rc := rcRes.(*route.RouteConfiguration)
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
	})
})
