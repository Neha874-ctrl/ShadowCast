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
	"sync/atomic"

	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resource "github.com/envoyproxy/go-control-plane/pkg/resource/v3"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
)

var _ = Describe("ShadowPolicy Controller", func() {
	Context("When reconciling policies dynamically", func() {
		ctx := context.Background()

		cleanupPolicy := func(nn types.NamespacedName) {
			p := &trafficv1alpha1.ShadowPolicy{}
			if err := k8sClient.Get(ctx, nn, p); err == nil {
				Expect(k8sClient.Delete(ctx, p)).To(Succeed())
			}
		}

		It("should reconcile create, dynamic percentage update, and Envoy verification", func() {
			nn := types.NamespacedName{Name: "test-dyn-resource", Namespace: "default"}
			defer cleanupPolicy(nn)

			var envoyPct atomic.Int32
			envoyPct.Store(10)
			mockEnvoy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				payload := map[string]any{
					"configs": []map[string]any{
						{
							"@type": "type.googleapis.com/envoy.admin.v3.ClustersConfigDump",
							"dynamic_active_clusters": []map[string]any{
								{"version_info": "v-1", "cluster": map[string]any{"name": "order-service"}},
								{"version_info": "v-1", "cluster": map[string]any{"name": "shadow-service"}},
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
																						"cluster": "order-service",
																						"request_mirror_policies": []map[string]any{
																							{
																								"cluster": "shadow-service",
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

			policy := &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn.Name, Namespace: nn.Namespace},
				Spec: trafficv1alpha1.ShadowPolicySpec{
					SourceService:    "order-service",
					TargetService:    "shadow-service",
					MirrorPercentage: 10,
				},
			}
			Expect(k8sClient.Create(ctx, policy)).To(Succeed())

			snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: snapshotCache,
				EnvoyAdminURL: mockEnvoy.URL,
			}

			res, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(res.RequeueAfter).To(BeZero())

			updated := &trafficv1alpha1.ShadowPolicy{}
			Expect(k8sClient.Get(ctx, nn, updated)).To(Succeed())
			Expect(updated.Status.Active).To(BeTrue())
			Expect(meta.IsStatusConditionTrue(updated.Status.Conditions, ConditionReady)).To(BeTrue())
			Expect(meta.IsStatusConditionTrue(updated.Status.Conditions, ConditionEnvoySynced)).To(BeTrue())

			// Update mirrorPercentage to 50 while Envoy is still at 10 -> EnvoySynced must be False and requeue!
			updated.Spec.MirrorPercentage = 50
			Expect(k8sClient.Update(ctx, updated)).To(Succeed())
			res, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(res.RequeueAfter).To(BeNumerically(">", 0))

			Expect(k8sClient.Get(ctx, nn, updated)).To(Succeed())
			Expect(updated.Status.Active).To(BeFalse())
			Expect(meta.IsStatusConditionFalse(updated.Status.Conditions, ConditionEnvoySynced)).To(BeTrue())

			// Once Envoy applies 50%, reconciliation marks EnvoySynced=True and Active=True
			envoyPct.Store(50)
			res, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn})
			Expect(err).NotTo(HaveOccurred())
			Expect(res.RequeueAfter).To(BeZero())
			Expect(k8sClient.Get(ctx, nn, updated)).To(Succeed())
			Expect(updated.Status.Active).To(BeTrue())
			Expect(meta.IsStatusConditionTrue(updated.Status.Conditions, ConditionEnvoySynced)).To(BeTrue())
		})

		It("should preserve unrelated policies when one policy is deleted", func() {
			nn1 := types.NamespacedName{Name: "multi-a", Namespace: "default"}
			nn2 := types.NamespacedName{Name: "multi-b", Namespace: "default"}
			defer cleanupPolicy(nn1)
			defer cleanupPolicy(nn2)

			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn1.Name, Namespace: nn1.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "order-service", TargetService: "shadow-a", MirrorPercentage: 20},
			})).To(Succeed())
			Expect(k8sClient.Create(ctx, &trafficv1alpha1.ShadowPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: nn2.Name, Namespace: nn2.Namespace},
				Spec:       trafficv1alpha1.ShadowPolicySpec{SourceService: "billing-service", TargetService: "shadow-b", MirrorPercentage: 40},
			})).To(Succeed())

			snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
			reconciler := &ShadowPolicyReconciler{
				Client:        k8sClient,
				Scheme:        k8sClient.Scheme(),
				SnapshotCache: snapshotCache,
			}

			_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn1})
			Expect(err).NotTo(HaveOccurred())

			snap, err := snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("shadow-a"))
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("shadow-b"))

			// Delete policy A and verify policy B remains intact in the snapshot
			p1 := &trafficv1alpha1.ShadowPolicy{}
			Expect(k8sClient.Get(ctx, nn1, p1)).To(Succeed())
			Expect(k8sClient.Delete(ctx, p1)).To(Succeed())
			_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: nn1})
			Expect(err).NotTo(HaveOccurred())

			snap, err = snapshotCache.GetSnapshot(TargetNodeID)
			Expect(err).NotTo(HaveOccurred())
			Expect(snap.GetResources(resource.ClusterType)).NotTo(HaveKey("shadow-a"))
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("billing-service"))
			Expect(snap.GetResources(resource.ClusterType)).To(HaveKey("shadow-b"))

			// Confirm policy A is genuinely deleted
			err = k8sClient.Get(ctx, nn1, p1)
			Expect(errors.IsNotFound(err)).To(BeTrue())
		})
	})
})
