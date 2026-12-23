#!/usr/bin/env bash
# Generate the local CA and the MQTT TLS server certificate for the feeder.
#
#   CA:     certs/ca.crt + certs/ca.key        (keep ca.key private, NOT mounted)
#   Server: certs/server.crt + certs/server.key -> copied to mosquitto/config/certs
#   Feeder: certs/ca.crt -> copied to feeder-push/AmazonRootCA1.pem
#           (that file will be pushed to /oem/usr/lib/AmazonRootCA1.pem on the feeder)
#
# Idempotent: does nothing if certs already exist unless FORCE=1.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CERTDIR="$ROOT/certs"
MOSQ_CERTS="$ROOT/mosquitto/config/certs"
FEEDER_PUSH="$ROOT/feeder-push"
HOSTNAME_DEVICE="purina-catfeeder.niotp.com"

if ! command -v openssl >/dev/null 2>&1; then
  echo "ERROR: openssl is required (sudo apt-get install -y openssl)" >&2
  exit 1
fi

if [ -f "$CERTDIR/server.crt" ] && [ -f "$CERTDIR/server.key" ] && [ -f "$CERTDIR/ca.crt" ] && [ "${FORCE:-0}" != "1" ]; then
  echo "Certs already exist in $CERTDIR (set FORCE=1 to regenerate)."
else
  mkdir -p "$CERTDIR"
  umask 077
  # Use an EC P-256 CA: its PEM is ~640 bytes, small enough to fit in the
  # feeder's built-in CA slot (1192 bytes incl. NUL) when we patch the binary.
  # The server certificate below keeps an RSA 2048 key and is signed by this CA.
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 \
    -out "$CERTDIR/ca.key" >/dev/null 2>&1
  openssl req -x509 -new -key "$CERTDIR/ca.key" -days 3650 \
    -out "$CERTDIR/ca.crt" \
    -subj "/CN=Petivity Local Root CA" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" >/dev/null 2>&1

  echo "Generating server key + certificate for $HOSTNAME_DEVICE..."
  openssl req -newkey rsa:2048 -nodes \
    -keyout "$CERTDIR/server.key" -out "$CERTDIR/server.csr" \
    -subj "/CN=$HOSTNAME_DEVICE" >/dev/null 2>&1

  cat > "$CERTDIR/server.ext" <<EOF
basicConstraints=CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:$HOSTNAME_DEVICE
EOF

  openssl x509 -req -in "$CERTDIR/server.csr" \
    -CA "$CERTDIR/ca.crt" -CAkey "$CERTDIR/ca.key" -CAcreateserial \
    -out "$CERTDIR/server.crt" -days 825 -sha256 \
    -extfile "$CERTDIR/server.ext" >/dev/null 2>&1

  rm -f "$CERTDIR/server.csr"
  umask 022
fi

# Verify chain (and hostname on OpenSSL versions that support -verify_hostname)
openssl verify -CAfile "$CERTDIR/ca.crt" "$CERTDIR/server.crt" >/dev/null
if openssl verify -help 2>&1 | grep -q -- "-verify_hostname"; then
  openssl verify -CAfile "$CERTDIR/ca.crt" -verify_hostname "$HOSTNAME_DEVICE" "$CERTDIR/server.crt" >/dev/null
fi

# Install readable copies for Mosquitto (container runs as uid 1883) and feeder push.
mkdir -p "$MOSQ_CERTS" "$FEEDER_PUSH"
chmod 644 "$CERTDIR/ca.crt" "$CERTDIR/server.crt" "$CERTDIR/server.key"
cp "$CERTDIR/ca.crt" "$MOSQ_CERTS/ca.crt"
cp "$CERTDIR/server.crt" "$MOSQ_CERTS/server.crt"
cp "$CERTDIR/server.key" "$MOSQ_CERTS/server.key"
cp "$CERTDIR/ca.crt" "$FEEDER_PUSH/AmazonRootCA1.pem"
chmod 644 "$MOSQ_CERTS/"* "$FEEDER_PUSH/AmazonRootCA1.pem"

echo
echo "Certificate files ready:"
echo "  CA cert (for feeder / inspect):      $FEEDER_PUSH/AmazonRootCA1.pem"
echo "  Broker cert/key (mounted read-only): $MOSQ_CERTS/{ca.crt,server.crt,server.key}"
echo "  CA private key (keep private):       $CERTDIR/ca.key"
echo
openssl x509 -in "$CERTDIR/server.crt" -noout -subject -issuer -dates
