# Optional xDS Mutual TLS (mTLS) Guide

ShadowCast preserves plaintext in-cluster xDS gRPC (`:18000`) by default for backward compatibility with existing Kind deployments. When deploying in shared or production environments, enable strict mutual TLS (mTLS) so both Envoy and the Go xDS control plane authenticate each other with TLS 1.2+.

## 1. Generate Certificates (Example Using `openssl`)

Do **not** commit generated `.key` files to Git (already ignored by `.gitignore`).

```bash
mkdir -p /tmp/shadowcast-xds-certs && cd /tmp/shadowcast-xds-certs

# 1. Internal CA
openssl genrsa -out ca.key 4096
openssl req -x509 -new -nodes -key ca.key -sha256 -days 365 \
  -subj "/CN=shadowcast-xds-ca" -out ca.crt

# 2. Control-plane server certificate (SAN must match envoy.xdsTls.sni)
openssl genrsa -out server.key 2048
openssl req -new -key server.key -subj "/CN=shadowcast-xds" -out server.csr
printf "subjectAltName=DNS:shadowcast-xds,DNS:localhost,IP:127.0.0.1,IP:172.18.0.1\nextendedKeyUsage=serverAuth\n" > server.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out server.crt -days 90 -sha256 -extfile server.ext

# 3. Envoy client certificate
openssl genrsa -out client.key 2048
openssl req -new -key client.key -subj "/CN=shadowcast-envoy" -out client.csr
printf "extendedKeyUsage=clientAuth\n" > client.ext
openssl x509 -req -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out client.crt -days 90 -sha256 -extfile client.ext
```

## 2. Create the Kubernetes Secret for Envoy

```bash
kubectl create secret generic shadowcast-envoy-xds-tls \
  --from-file=tls.crt=/tmp/shadowcast-xds-certs/client.crt \
  --from-file=tls.key=/tmp/shadowcast-xds-certs/client.key \
  --from-file=ca.crt=/tmp/shadowcast-xds-certs/ca.crt \
  -n default
```

## 3. Enable mTLS in Helm & the Go Operator

```bash
# Helm (mounts secret read-only with mode 0400 and enforces UpstreamTlsContext + SAN verification)
helm template shadowcast charts/shadowcast \
  --set envoy.mode=xds \
  --set envoy.xdsTls.enabled=true \
  --set envoy.xdsTls.existingSecret=shadowcast-envoy-xds-tls \
  --set envoy.xdsTls.sni=shadowcast-xds

# Go operator (fails closed if any certificate/key/CA is missing, invalid, or expired)
go run ./cmd/main.go \
  --xds-port=18000 \
  --xds-tls-enabled=true \
  --xds-tls-cert=/tmp/shadowcast-xds-certs/server.crt \
  --xds-tls-key=/tmp/shadowcast-xds-certs/server.key \
  --xds-tls-ca=/tmp/shadowcast-xds-certs/ca.crt
```

## 4. Rotation

1. Issue new server/client certificates signed by the existing (or dual-trust) CA.
2. Update the Kubernetes Secret (`kubectl create secret generic ... --dry-run=client -o yaml | kubectl apply -f -`).
3. Restart Envoy and the Go operator (they fail closed rather than downgrading to plaintext if a rotated file is invalid).
4. Clean up temporary certificate files outside the Secret store.
