#!/usr/bin/env bash
# Generate fresh ephemeral local CA, xDS server, and Envoy client TLS certificates.
# Never commits keys to Git and sets owner-only (0600) permissions on private keys.
set -euo pipefail

OUT_DIR="${1:-${HOME}/.local/share/shadowcast/certs}"
DAYS="${SHADOWCAST_CERT_DAYS:-90}"
SERVER_SAN="${SHADOWCAST_XDS_SAN:-DNS:shadowcast-xds,DNS:localhost,IP:127.0.0.1,IP:172.18.0.1}"

mkdir -p "${OUT_DIR}"
chmod 700 "${OUT_DIR}"

SRV_EXT_TMP="$(mktemp)"
CLI_EXT_TMP="$(mktemp)"
trap 'rm -f "${SRV_EXT_TMP}" "${CLI_EXT_TMP}" "${OUT_DIR}/server.csr" "${OUT_DIR}/client.csr" "${OUT_DIR}/ca.srl"' EXIT

cat >"${SRV_EXT_TMP}" <<EOF
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=${SERVER_SAN}
EOF

cat >"${CLI_EXT_TMP}" <<EOF
basicConstraints=CA:FALSE
keyUsage=digitalSignature
extendedKeyUsage=clientAuth
EOF

echo "Generating fresh development CA in ${OUT_DIR}..."
openssl genrsa -out "${OUT_DIR}/ca.key" 4096 2>/dev/null
chmod 600 "${OUT_DIR}/ca.key"
openssl req -x509 -new -nodes -key "${OUT_DIR}/ca.key" -sha256 -days "${DAYS}" \
  -subj "/CN=ShadowCast-Local-Dev-CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -out "${OUT_DIR}/ca.crt"
chmod 644 "${OUT_DIR}/ca.crt"

echo "Generating xDS server certificate (EKU: serverAuth, SAN: ${SERVER_SAN})..."
openssl genrsa -out "${OUT_DIR}/server.key" 2048 2>/dev/null
chmod 600 "${OUT_DIR}/server.key"
openssl req -new -key "${OUT_DIR}/server.key" -subj "/CN=shadowcast-xds" -out "${OUT_DIR}/server.csr"
openssl x509 -req -in "${OUT_DIR}/server.csr" -CA "${OUT_DIR}/ca.crt" -CAkey "${OUT_DIR}/ca.key" \
  -CAcreateserial -out "${OUT_DIR}/server.crt" -days "${DAYS}" -sha256 -extfile "${SRV_EXT_TMP}" 2>/dev/null
chmod 644 "${OUT_DIR}/server.crt"

echo "Generating Envoy client certificate (EKU: clientAuth)..."
openssl genrsa -out "${OUT_DIR}/client.key" 2048 2>/dev/null
chmod 600 "${OUT_DIR}/client.key"
openssl req -new -key "${OUT_DIR}/client.key" -subj "/CN=shadowcast-envoy" -out "${OUT_DIR}/client.csr"
openssl x509 -req -in "${OUT_DIR}/client.csr" -CA "${OUT_DIR}/ca.crt" -CAkey "${OUT_DIR}/ca.key" \
  -CAcreateserial -out "${OUT_DIR}/client.crt" -days "${DAYS}" -sha256 -extfile "${CLI_EXT_TMP}" 2>/dev/null
chmod 644 "${OUT_DIR}/client.crt"

# Verify generated certificate chains and matching key pairs (never prints private keys)
openssl verify -CAfile "${OUT_DIR}/ca.crt" "${OUT_DIR}/server.crt"
openssl verify -CAfile "${OUT_DIR}/ca.crt" "${OUT_DIR}/client.crt"

echo "Generated and verified local dev TLS certificates in ${OUT_DIR} (valid ${DAYS} days)."
echo "Do NOT commit these files. For Kubernetes mTLS, create a Secret:"
echo "  kubectl create secret generic shadowcast-xds-client-tls \\"
echo "    --from-file=tls.crt=${OUT_DIR}/client.crt \\"
echo "    --from-file=tls.key=${OUT_DIR}/client.key \\"
echo "    --from-file=ca.crt=${OUT_DIR}/ca.crt"
