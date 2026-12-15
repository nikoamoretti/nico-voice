#!/usr/bin/env bash
# Creates a persistent self-signed code-signing identity "VoiceOSDevCert" in the login keychain.
# A stable identity keeps the CDHash-independent designated requirement, so TCC grants survive rebuilds.
set -euo pipefail
NAME="VoiceOSDevCert"
KC="$HOME/Library/Keychains/login.keychain-db"

if security find-certificate -c "$NAME" "$KC" >/dev/null 2>&1; then
  echo "$NAME already present"; exit 0
fi

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/cert.cnf" <<EOF
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = $NAME
[ext]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = critical,codeSigning
EOF
OPENSSL=/usr/bin/openssl
[ -x /opt/homebrew/bin/openssl ] && OPENSSL=/opt/homebrew/bin/openssl
"$OPENSSL" req -x509 -newkey rsa:2048 -nodes -days 3650 -config "$tmp/cert.cnf" \
  -keyout "$tmp/key.pem" -out "$tmp/cert.pem" 2>/dev/null
PW="$(uuidgen)"
# -legacy / -certpbe options keep the p12 importable by macOS security(1)
"$OPENSSL" pkcs12 -export -inkey "$tmp/key.pem" -in "$tmp/cert.pem" -out "$tmp/id.p12" \
  -passout "pass:$PW" -certpbe PBE-SHA1-3DES -keypbe PBE-SHA1-3DES -macalg sha1 2>/dev/null \
  || "$OPENSSL" pkcs12 -export -legacy -inkey "$tmp/key.pem" -in "$tmp/cert.pem" -out "$tmp/id.p12" -passout "pass:$PW"

security import "$tmp/id.p12" -k "$KC" -P "$PW" -T /usr/bin/codesign -T /usr/bin/security >/dev/null
# Trust for code signing in the user domain. May show one macOS auth dialog; if it is refused, signing still works by name.
security add-trusted-cert -r trustRoot -p codeSign -k "$KC" "$tmp/cert.pem" 2>&1 \
  || echo "note: trust step skipped (needs user auth); codesign by name still works"
# Allow codesign to use the key without a prompt each build (needs the keychain password only if locked).
security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "" "$KC" >/dev/null 2>&1 || true
echo "created $NAME"
security find-identity -p codesigning | grep "$NAME" || security find-certificate -c "$NAME" "$KC" | head -2
