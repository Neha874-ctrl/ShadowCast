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

package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
)

// ShadowPolicySpec defines the desired state of ShadowPolicy
type ShadowPolicySpec struct {
	// SourceService is the Kubernetes Service name receiving primary traffic.
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	SourceService string `json:"sourceService"`

	// TargetService is the Kubernetes Service name receiving mirrored shadow traffic.
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	TargetService string `json:"targetService"`

	// MirrorPercentage is the percentage (0-100) of matching requests mirrored to TargetService.
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=100
	MirrorPercentage int32 `json:"mirrorPercentage"`

	// IgnoredFields lists JSON field names ignored during differential response comparison.
	IgnoredFields []string `json:"ignoredFields,omitempty"`

	// Headers optionally restricts mirroring to requests matching all specified headers.
	Headers []HeaderMatch `json:"headers,omitempty"`
}

type HeaderMatch struct {
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	Name  string `json:"name"`
	Value string `json:"value,omitempty"`
	Exact string `json:"exact,omitempty"`
}

// ShadowPolicyStatus defines the observed state of ShadowPolicy.
type ShadowPolicyStatus struct {
	Active bool `json:"active"`
	// ResolvedSourceCluster is the canonical Envoy cluster name assigned to SourceService by the operator.
	ResolvedSourceCluster string `json:"resolvedSourceCluster,omitempty"`
	// ResolvedShadowCluster is the canonical Envoy cluster name assigned to TargetService by the operator.
	// When multiple active policies share a targetService, this carries the disambiguated per-policy name.
	// Cleared when mirrorPercentage is 0 or the policy is invalid/conflicting.
	ResolvedShadowCluster string `json:"resolvedShadowCluster,omitempty"`
	// MergedCatchAllRoute is true when this policy shares a catch-all Envoy route with another policy,
	// so per-route X-Shadow-Session-ID header injection is intentionally suppressed to avoid misattribution.
	MergedCatchAllRoute   bool               `json:"mergedCatchAllRoute,omitempty"`
	TotalRequestsMirrored int64              `json:"totalRequestsMirrored,omitempty"`
	Conditions            []metav1.Condition `json:"conditions,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status

// ShadowPolicy is the Schema for the shadowpolicies API
type ShadowPolicy struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   ShadowPolicySpec   `json:"spec,omitempty"`
	Status ShadowPolicyStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// ShadowPolicyList contains a list of ShadowPolicy
type ShadowPolicyList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []ShadowPolicy `json:"items"`
}

func init() {
	SchemeBuilder.Register(func(s *runtime.Scheme) error {
		s.AddKnownTypes(SchemeGroupVersion, &ShadowPolicy{}, &ShadowPolicyList{})
		return nil
	})
}
