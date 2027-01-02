package xds

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"

	corev3 "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	discoveryv3 "github.com/envoyproxy/go-control-plane/envoy/service/discovery/v3"
	cachev3 "github.com/envoyproxy/go-control-plane/pkg/cache/v3"
	resourcev3 "github.com/envoyproxy/go-control-plane/pkg/resource/v3"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/credentials/insecure"
)

type testCA struct {
	cert    *x509.Certificate
	key     *ecdsa.PrivateKey
	pemPath string
}

func newTestCA(t *testing.T, dir, cn string) *testCA {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: cn},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	parsed, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	pemPath := filepath.Join(dir, cn+".crt")
	if err := os.WriteFile(pemPath, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	return &testCA{cert: parsed, key: key, pemPath: pemPath}
}

func (ca *testCA) issueLeaf(t *testing.T, dir, name string, dnsNames []string, extUsage x509.ExtKeyUsage, notBefore, notAfter time.Time) (certPath, keyPath string) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	serial, _ := rand.Int(rand.Reader, big.NewInt(1<<62))
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: name},
		NotBefore:    notBefore,
		NotAfter:     notAfter,
		KeyUsage:     x509.KeyUsageDigitalSignature | x509.KeyUsageKeyEncipherment,
		ExtKeyUsage:  []x509.ExtKeyUsage{extUsage},
		DNSNames:     dnsNames,
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, ca.cert, &key.PublicKey, ca.key)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	certPath = filepath.Join(dir, name+".crt")
	keyPath = filepath.Join(dir, name+".key")
	if err := os.WriteFile(certPath, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(keyPath, pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER}), 0o600); err != nil {
		t.Fatal(err)
	}
	return certPath, keyPath
}

func freePort(t *testing.T) int {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := lis.Addr().(*net.TCPAddr).Port
	_ = lis.Close()
	return port
}

func TestXDSServer_MTLS_ValidAndRejectedCases(t *testing.T) {
	dir := t.TempDir()
	now := time.Now()
	ca := newTestCA(t, dir, "shadowcast-test-ca")
	untrustedCA := newTestCA(t, dir, "untrusted-ca")

	srvCert, srvKey := ca.issueLeaf(t, dir, "server", []string{"shadowcast-xds"}, x509.ExtKeyUsageServerAuth, now.Add(-time.Hour), now.Add(time.Hour))
	cliCert, cliKey := ca.issueLeaf(t, dir, "client", nil, x509.ExtKeyUsageClientAuth, now.Add(-time.Hour), now.Add(time.Hour))
	untrustedCliCert, untrustedCliKey := untrustedCA.issueLeaf(t, dir, "bad-client", nil, x509.ExtKeyUsageClientAuth, now.Add(-time.Hour), now.Add(time.Hour))
	expiredCliCert, expiredCliKey := ca.issueLeaf(t, dir, "expired-client", nil, x509.ExtKeyUsageClientAuth, now.Add(-48*time.Hour), now.Add(-24*time.Hour))

	// Fails closed when certs are missing (must never downgrade to plaintext)
	if err := RunServerWithOptions(context.Background(), cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil), freePort(t), nil, &TLSConfig{
		Enabled:  true,
		CertFile: filepath.Join(dir, "missing.crt"),
		KeyFile:  srvKey,
		CAFile:   ca.pemPath,
	}); err == nil {
		t.Fatal("expected failure when mTLS cert file is missing")
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	port := freePort(t)
	addr := net.JoinHostPort("127.0.0.1", itoa(port))
	cache := cachev3.NewSnapshotCache(false, cachev3.IDHash{}, nil)
	snap, err := BuildFallbackSnapshotWithOptions("v-mtls-1", SnapshotOptions{ListenerPort: 10001})
	if err != nil {
		t.Fatal(err)
	}
	if err := cache.SetSnapshot(ctx, "shadowcast-envoy", snap); err != nil {
		t.Fatal(err)
	}

	go func() {
		_ = RunServerWithOptions(ctx, cache, port, NewConnectionTracker(), &TLSConfig{
			Enabled:  true,
			CertFile: srvCert,
			KeyFile:  srvKey,
			CAFile:   ca.pemPath,
		})
	}()

	tryADS := func(creds credentials.TransportCredentials, name string) error {
		conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(creds))
		if err != nil {
			return err
		}
		defer func() { _ = conn.Close() }()
		stream, err := discoveryv3.NewAggregatedDiscoveryServiceClient(conn).StreamAggregatedResources(ctx)
		if err != nil {
			return err
		}
		if err := stream.Send(&discoveryv3.DiscoveryRequest{
			Node:    &corev3.Node{Id: "shadowcast-envoy"},
			TypeUrl: resourcev3.ListenerType,
		}); err != nil {
			return err
		}
		_, err = stream.Recv()
		return err
	}

	// Wait until server accepts valid mTLS client
	validCreds, err := LoadClientTLSCredentials(TLSConfig{Enabled: true, CertFile: cliCert, KeyFile: cliKey, CAFile: ca.pemPath}, "shadowcast-xds")
	if err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	var lastErr error
	for time.Now().Before(deadline) {
		if lastErr = tryADS(validCreds, "valid"); lastErr == nil {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if lastErr != nil {
		t.Fatalf("expected valid mTLS connection to succeed, got: %v", lastErr)
	}

	// Plaintext client must be rejected
	if err := tryADS(insecure.NewCredentials(), "plaintext"); err == nil {
		t.Error("expected plaintext client to be rejected by mTLS server")
	}

	// Untrusted client cert must be rejected
	badCreds, err := LoadClientTLSCredentials(TLSConfig{Enabled: true, CertFile: untrustedCliCert, KeyFile: untrustedCliKey, CAFile: ca.pemPath}, "shadowcast-xds")
	if err != nil {
		t.Fatal(err)
	}
	if err := tryADS(badCreds, "untrusted-client"); err == nil {
		t.Error("expected untrusted client cert to be rejected")
	}

	// Expired client cert must be rejected
	expCreds, err := LoadClientTLSCredentials(TLSConfig{Enabled: true, CertFile: expiredCliCert, KeyFile: expiredCliKey, CAFile: ca.pemPath}, "shadowcast-xds")
	if err != nil {
		t.Fatal(err)
	}
	if err := tryADS(expCreds, "expired-client"); err == nil {
		t.Error("expected expired client cert to be rejected")
	}

	// Client trusting wrong CA must reject server certificate
	wrongCACreds, err := LoadClientTLSCredentials(TLSConfig{Enabled: true, CertFile: cliCert, KeyFile: cliKey, CAFile: untrustedCA.pemPath}, "shadowcast-xds")
	if err != nil {
		t.Fatal(err)
	}
	if err := tryADS(wrongCACreds, "untrusted-server"); err == nil {
		t.Error("expected client to reject server cert signed by untrusted CA")
	}
}

func itoa(n int) string {
	return string(big.NewInt(int64(n)).Text(10))
}
