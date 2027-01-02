package xds

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"os"
	"time"

	"google.golang.org/grpc/credentials"
)

// TLSConfig configures optional mutual TLS (mTLS) for the Envoy xDS gRPC server.
// When Enabled is false, plaintext gRPC is preserved for backward compatibility.
// When Enabled is true, all three PEM paths are mandatory and the server fails closed
// if any certificate or key is missing, unreadable, invalid, or expired.
type TLSConfig struct {
	Enabled  bool
	CertFile string
	KeyFile  string
	CAFile   string
}

func validateTLSPaths(cfg TLSConfig) error {
	if cfg.CertFile == "" {
		return errors.New("xDS mTLS enabled but cert file path is empty")
	}
	if cfg.KeyFile == "" {
		return errors.New("xDS mTLS enabled but key file path is empty")
	}
	if cfg.CAFile == "" {
		return errors.New("xDS mTLS enabled but CA file path is empty")
	}
	return nil
}

func loadCAPool(caFile string) (*x509.CertPool, error) {
	caPEM, err := os.ReadFile(caFile)
	if err != nil {
		return nil, fmt.Errorf("failed to read xDS CA certificate file: %w", err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, errors.New("failed to parse any valid certificate from xDS CA file")
	}
	return pool, nil
}

func loadAndVerifyKeyPair(certFile, keyFile string, requiredEKU x509.ExtKeyUsage) (tls.Certificate, error) {
	cert, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		return tls.Certificate{}, err
	}
	if len(cert.Certificate) > 0 {
		leaf, parseErr := x509.ParseCertificate(cert.Certificate[0])
		if parseErr != nil {
			return tls.Certificate{}, fmt.Errorf("failed to parse leaf certificate: %w", parseErr)
		}
		now := time.Now()
		if now.Before(leaf.NotBefore) {
			return tls.Certificate{}, fmt.Errorf("certificate is not yet valid (notBefore=%s)", leaf.NotBefore.Format(time.RFC3339))
		}
		if now.After(leaf.NotAfter) {
			return tls.Certificate{}, fmt.Errorf("certificate has expired (notAfter=%s)", leaf.NotAfter.Format(time.RFC3339))
		}
		if requiredEKU != x509.ExtKeyUsageAny {
			hasEKU := false
			for _, eku := range leaf.ExtKeyUsage {
				if eku == requiredEKU || eku == x509.ExtKeyUsageAny {
					hasEKU = true
					break
				}
			}
			if !hasEKU {
				return tls.Certificate{}, fmt.Errorf("certificate missing required extended key usage (%v)", requiredEKU)
			}
		}
	}
	return cert, nil
}

// LoadServerTLSCredentials constructs strict mTLS gRPC server credentials requiring and
// verifying client certificates against the configured CA bundle.
func LoadServerTLSCredentials(cfg TLSConfig) (credentials.TransportCredentials, error) {
	if err := validateTLSPaths(cfg); err != nil {
		return nil, err
	}
	cert, err := loadAndVerifyKeyPair(cfg.CertFile, cfg.KeyFile, x509.ExtKeyUsageServerAuth)
	if err != nil {
		return nil, fmt.Errorf("failed to load xDS server certificate/key pair: %w", err)
	}
	caPool, err := loadCAPool(cfg.CAFile)
	if err != nil {
		return nil, err
	}
	return credentials.NewTLS(&tls.Config{
		MinVersion:   tls.VersionTLS12,
		Certificates: []tls.Certificate{cert},
		ClientAuth:   tls.RequireAndVerifyClientCert,
		ClientCAs:    caPool,
	}), nil
}

// LoadClientTLSCredentials constructs strict mTLS gRPC client credentials verifying the
// server certificate against the configured CA bundle and expected serverName/SAN.
func LoadClientTLSCredentials(cfg TLSConfig, serverName string) (credentials.TransportCredentials, error) {
	if err := validateTLSPaths(cfg); err != nil {
		return nil, err
	}
	cert, err := loadAndVerifyKeyPair(cfg.CertFile, cfg.KeyFile, x509.ExtKeyUsageClientAuth)
	if err != nil {
		return nil, fmt.Errorf("failed to load xDS client certificate/key pair: %w", err)
	}
	caPool, err := loadCAPool(cfg.CAFile)
	if err != nil {
		return nil, err
	}
	return credentials.NewTLS(&tls.Config{
		MinVersion:   tls.VersionTLS12,
		Certificates: []tls.Certificate{cert},
		RootCAs:      caPool,
		ServerName:   serverName,
	}), nil
}
