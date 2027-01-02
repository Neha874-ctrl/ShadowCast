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

package main

import (
	"crypto/tls"
	"flag"
	"os"
	"time"

	// Import all Kubernetes client auth plugins (e.g. Azure, GCP, OIDC, etc.)
	// to ensure that exec-entrypoint and run can make use of them.
	_ "k8s.io/client-go/plugin/pkg/client/auth"

	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	"k8s.io/apimachinery/pkg/runtime"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"
	"sigs.k8s.io/controller-runtime/pkg/metrics/filters"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"
	"sigs.k8s.io/controller-runtime/pkg/webhook"

	trafficv1alpha1 "github.com/neha874-ctrl/shadowcast/api/v1alpha1"
	"github.com/neha874-ctrl/shadowcast/internal/controller"
	shadowmetrics "github.com/neha874-ctrl/shadowcast/internal/metrics"
	"github.com/neha874-ctrl/shadowcast/internal/xds"
	// +kubebuilder:scaffold:imports
)

var (
	scheme   = runtime.NewScheme()
	setupLog = ctrl.Log.WithName("setup")
)

func init() {
	utilruntime.Must(clientgoscheme.AddToScheme(scheme))

	utilruntime.Must(trafficv1alpha1.AddToScheme(scheme))
	// +kubebuilder:scaffold:scheme
}

// nolint:gocyclo
func main() {
	var metricsAddr string
	var metricsCertPath, metricsCertName, metricsCertKey string
	var webhookCertPath, webhookCertName, webhookCertKey string
	var webhookPort int
	var enableLeaderElection bool
	var probeAddr string
	var xdsPort int
	var xdsTLSEnabled bool
	var xdsTLSCert, xdsTLSKey, xdsTLSCA string
	var envoyAdminURL string
	var prometheusURL string
	var mirrorStatsInterval time.Duration
	var secureMetrics bool
	var enableHTTP2 bool
	var tlsOpts []func(*tls.Config)
	flag.StringVar(&metricsAddr, "metrics-bind-address", "0", "The address the metrics endpoint binds to. "+
		"Use :8443 for HTTPS or :8080 for HTTP, or leave as 0 to disable the metrics service.")
	flag.StringVar(&probeAddr, "health-probe-bind-address", ":8081", "The address the probe endpoint binds to.")
	flag.IntVar(&xdsPort, "xds-port", 18000, "The port the Envoy xDS v3 gRPC server binds to.")
	flag.BoolVar(&xdsTLSEnabled, "xds-tls-enabled", os.Getenv("XDS_TLS_ENABLED") == "true" || os.Getenv("XDS_TLS_ENABLED") == "1",
		"Enable optional mutual TLS (mTLS) for the Envoy xDS gRPC server.")
	flag.StringVar(&xdsTLSCert, "xds-tls-cert", os.Getenv("XDS_TLS_CERT"), "Path to xDS server TLS certificate PEM (required when --xds-tls-enabled).")
	flag.StringVar(&xdsTLSKey, "xds-tls-key", os.Getenv("XDS_TLS_KEY"), "Path to xDS server TLS private key PEM (required when --xds-tls-enabled).")
	flag.StringVar(&xdsTLSCA, "xds-tls-ca", os.Getenv("XDS_TLS_CA"), "Path to trusted client CA PEM (required when --xds-tls-enabled).")
	flag.StringVar(&envoyAdminURL, "envoy-admin-url", os.Getenv("ENVOY_ADMIN_URL"),
		"Optional Envoy admin URL (e.g. http://127.0.0.1:9901) used to verify /config_dump sync.")
	flag.StringVar(&prometheusURL, "prometheus-url", os.Getenv("PROMETHEUS_URL"),
		"Optional Prometheus base URL (e.g. http://localhost:9090) used to populate status.totalRequestsMirrored.")
	flag.DurationVar(&mirrorStatsInterval, "mirror-stats-interval", 15*time.Second,
		"Polling interval for syncing status.totalRequestsMirrored from Prometheus or Envoy /stats.")
	flag.BoolVar(&enableLeaderElection, "leader-elect", false,
		"Enable leader election for controller manager. "+
			"Enabling this will ensure there is only one active controller manager.")
	flag.BoolVar(&secureMetrics, "metrics-secure", true,
		"If set, the metrics endpoint is served securely via HTTPS. Use --metrics-secure=false to use HTTP instead.")
	flag.StringVar(&webhookCertPath, "webhook-cert-path", "", "The directory that contains the webhook certificate.")
	flag.StringVar(&webhookCertName, "webhook-cert-name", "tls.crt", "The name of the webhook certificate file.")
	flag.StringVar(&webhookCertKey, "webhook-cert-key", "tls.key", "The name of the webhook key file.")
	flag.IntVar(&webhookPort, "webhook-port", 9443, "Port the webhook server listens on. "+
		"Defaults to 9443. Set -1 to disable the webhook server.")
	flag.StringVar(&metricsCertPath, "metrics-cert-path", "",
		"The directory that contains the metrics server certificate.")
	flag.StringVar(&metricsCertName, "metrics-cert-name", "tls.crt", "The name of the metrics server certificate file.")
	flag.StringVar(&metricsCertKey, "metrics-cert-key", "tls.key", "The name of the metrics server key file.")
	flag.BoolVar(&enableHTTP2, "enable-http2", false,
		"If set, HTTP/2 will be enabled for the metrics and webhook servers")
	opts := zap.Options{
		Development: true,
	}
	opts.BindFlags(flag.CommandLine)
	flag.Parse()

	ctrl.SetLogger(zap.New(zap.UseFlagOptions(&opts)))

	// if the enable-http2 flag is false (the default), http/2 should be disabled
	// due to its vulnerabilities. More specifically, disabling http/2 will
	// prevent from being vulnerable to the HTTP/2 Stream Cancellation and
	// Rapid Reset CVEs. For more information see:
	// - https://github.com/advisories/GHSA-qppj-fm5r-hxr3
	// - https://github.com/advisories/GHSA-4374-p667-p6c8
	disableHTTP2 := func(c *tls.Config) {
		setupLog.Info("Disabling HTTP/2")
		c.NextProtos = []string{"http/1.1"}
	}

	if !enableHTTP2 {
		tlsOpts = append(tlsOpts, disableHTTP2)
	}

	// Initial webhook TLS options
	webhookTLSOpts := tlsOpts
	webhookServerOptions := webhook.Options{
		TLSOpts: webhookTLSOpts,
		Port:    webhookPort,
	}

	if len(webhookCertPath) > 0 {
		setupLog.Info("Initializing webhook certificate watcher using provided certificates",
			"webhook-cert-path", webhookCertPath, "webhook-cert-name", webhookCertName, "webhook-cert-key", webhookCertKey)

		webhookServerOptions.CertDir = webhookCertPath
		webhookServerOptions.CertName = webhookCertName
		webhookServerOptions.KeyName = webhookCertKey
	}

	webhookServer := webhook.NewServer(webhookServerOptions)

	metricsServerOptions := metricsserver.Options{
		BindAddress:   metricsAddr,
		SecureServing: secureMetrics,
		TLSOpts:       tlsOpts,
	}

	if secureMetrics {
		metricsServerOptions.FilterProvider = filters.WithAuthenticationAndAuthorization
	}

	if len(metricsCertPath) > 0 {
		setupLog.Info("Initializing metrics certificate watcher using provided certificates",
			"metrics-cert-path", metricsCertPath, "metrics-cert-name", metricsCertName, "metrics-cert-key", metricsCertKey)

		metricsServerOptions.CertDir = metricsCertPath
		metricsServerOptions.CertName = metricsCertName
		metricsServerOptions.KeyName = metricsCertKey
	}

	mgr, err := ctrl.NewManager(ctrl.GetConfigOrDie(), ctrl.Options{
		Scheme:                 scheme,
		Metrics:                metricsServerOptions,
		WebhookServer:          webhookServer,
		HealthProbeBindAddress: probeAddr,
		LeaderElection:         enableLeaderElection,
		LeaderElectionID:       "99814771.shadowcast.io",
	})
	if err != nil {
		setupLog.Error(err, "Failed to start manager")
		os.Exit(1)
	}

	// Initialize Envoy xDS Snapshot Cache, stream connection tracker, and mirror stats fetcher
	snapshotCache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
	xdsTracker := xds.NewConnectionTracker()
	var mirrorFetcher shadowmetrics.MirrorStatsFetcher
	if prometheusURL != "" {
		mirrorFetcher = shadowmetrics.NewPrometheusMirrorFetcher(prometheusURL, os.Getenv("MIRROR_COUNT_PROMQL"))
		setupLog.Info("Configured Prometheus source for status.totalRequestsMirrored", "url", prometheusURL)
	} else if envoyAdminURL != "" {
		mirrorFetcher = shadowmetrics.NewEnvoyAdminMirrorFetcher(envoyAdminURL)
		setupLog.Info("Configured Envoy admin /stats source for status.totalRequestsMirrored", "url", envoyAdminURL)
	}
	reconciler := &controller.ShadowPolicyReconciler{
		Client:         mgr.GetClient(),
		Scheme:         mgr.GetScheme(),
		SnapshotCache:  snapshotCache,
		Tracker:        xdsTracker,
		EnvoyAdminURL:  envoyAdminURL,
		MetricsFetcher: mirrorFetcher,
		MirrorTracker:  shadowmetrics.NewMirrorCountTracker(),
	}
	// Set up ShadowPolicy Reconciler with SnapshotCache and xDS ACK tracker
	if err := reconciler.SetupWithManager(mgr); err != nil {
		setupLog.Error(err, "Failed to create controller", "controller", "shadowpolicy")
		os.Exit(1)
	}
	if mirrorFetcher != nil {
		if err := mgr.Add(&controller.MirrorStatsSyncer{
			Reconciler: reconciler,
			Interval:   mirrorStatsInterval,
		}); err != nil {
			setupLog.Error(err, "Failed to register mirror stats syncer")
			os.Exit(1)
		}
	}
	// +kubebuilder:scaffold:builder

	if err := mgr.AddHealthzCheck("healthz", healthz.Ping); err != nil {
		setupLog.Error(err, "Failed to set up health check")
		os.Exit(1)
	}
	if err := mgr.AddReadyzCheck("readyz", healthz.Ping); err != nil {
		setupLog.Error(err, "Failed to set up ready check")
		os.Exit(1)
	}

	ctx := ctrl.SetupSignalHandler()

	// Seed SnapshotCache with a valid, zero-cluster baseline snapshot so Envoy receives
	// a healthy config on startup even before any ShadowPolicy resources exist.
	baselineOpts := xds.DefaultSnapshotOptions()
	baselineVer := xds.ComputeSnapshotVersion(nil, baselineOpts)
	baselineSnap, err := xds.BuildFallbackSnapshotWithOptions(baselineVer, baselineOpts)
	if err != nil {
		setupLog.Error(err, "Failed to build initial baseline xDS snapshot")
		os.Exit(1)
	}
	if err := snapshotCache.SetSnapshot(ctx, controller.TargetNodeID, baselineSnap); err != nil {
		setupLog.Error(err, "Failed to seed initial baseline xDS snapshot")
		os.Exit(1)
	}
	setupLog.Info("Seeded baseline xDS snapshot", "nodeID", controller.TargetNodeID, "version", baselineVer)

	// Run xDS gRPC Server in background (plaintext by default; strict mTLS when enabled)
	xdsTLSCfg := &xds.TLSConfig{
		Enabled:  xdsTLSEnabled,
		CertFile: xdsTLSCert,
		KeyFile:  xdsTLSKey,
		CAFile:   xdsTLSCA,
	}
	go func() {
		if err := xds.RunServerWithOptions(ctx, snapshotCache, xdsPort, xdsTracker, xdsTLSCfg); err != nil {
			setupLog.Error(err, "Failed to run xDS gRPC server")
			os.Exit(1)
		}
	}()

	setupLog.Info("Starting manager")
	if err := mgr.Start(ctx); err != nil {
		setupLog.Error(err, "Failed to run manager")
		os.Exit(1)
	}
}
