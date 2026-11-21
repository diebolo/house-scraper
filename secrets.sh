#!/usr/bin/env bash
# Manage the encrypted secrets file on the raspi (logins per site, Telegram/Signal settings).
#
# The secrets are one JSON file (template: secrets.example.json), stored as a systemd credential
# encrypted with the Pi's root-only host key (/var/lib/systemd/credential.secret).
# vbt-map.service loads it with LoadCredentialEncrypted=huis-secrets:<that path>; vbt_map.py reads it from
# $CREDENTIALS_DIRECTORY. The plaintext only ever exists in RAM (/dev/shm while editing).
#
#   ./secrets.sh init         create the credential from the template, taking over the old
#                             vdl.conf / telegram.conf / signal.conf (then shredded), and add
#                             LoadCredentialEncrypted to vbt-map.service
#   ./secrets.sh show [SECTION]  print the decrypted JSON (all, or one section such as vdl)
#   ./secrets.sh edit         decrypt into RAM, open $EDITOR, check the JSON, encrypt, restart the service
#   ./secrets.sh run ARGS...  run vbt_map.py ARGS with the secrets (e.g. --test-notify, --telegram-chats)
#
# Needs sudo (asks for pi's password).
set -euo pipefail

NAME=huis-secrets
CRED=/etc/credstore.encrypted/$NAME.cred
DIR=$(cd "$(dirname "$0")" && pwd)
UNIT=vbt-map.service

encrypt() {  # plaintext file -> $CRED
  sudo mkdir -p -m 700 /etc/credstore.encrypted
  sudo systemd-creds encrypt --name="$NAME" "$1" "$CRED.new"
  sudo mv "$CRED.new" "$CRED"
}

ramfile() {  # a private temp file in RAM, removed on exit
  umask 077
  TMP=$(mktemp "/dev/shm/$NAME.XXXXXX")
  trap 'shred -u "$TMP" 2>/dev/null || rm -f "$TMP"' EXIT
}

case "${1:-}" in
init)
  if sudo test -e "$CRED"; then
    echo "$CRED already exists; use ./secrets.sh edit" >&2; exit 1
  fi
  ramfile
  # Template, filled with whatever the old plaintext config files contained
  python3 - "$DIR" > "$TMP" <<'EOF'
import json, os, sys
d = sys.argv[1]
secrets = json.load(open(os.path.join(d, "secrets.example.json")))
for section, name in (("vdl", "vdl.conf"), ("telegram", "telegram.conf"), ("signal", "signal.conf")):
    try:
        secrets[section].update(json.load(open(os.path.join(d, name))))
        print(f"took over {name}", file=sys.stderr)
    except FileNotFoundError:
        pass
print(json.dumps(secrets, indent=2, ensure_ascii=False))
EOF
  encrypt "$TMP"
  echo "Created $CRED"
  sudo mkdir -p /etc/systemd/system/$UNIT.d
  printf '[Service]\nLoadCredentialEncrypted=%s:%s\n' "$NAME" "$CRED" |
    sudo tee /etc/systemd/system/$UNIT.d/secrets.conf > /dev/null
  sudo systemctl daemon-reload
  sudo systemctl restart $UNIT
  echo "Added LoadCredentialEncrypted to $UNIT and restarted it"
  for f in vdl.conf telegram.conf signal.conf; do
    if [ -e "$DIR/$f" ]; then shred -u "$DIR/$f"; echo "Shredded $f"; fi
  done
  ;;
show)
  sudo systemd-creds decrypt --name="$NAME" "$CRED" - |
    python3 -c 'import json, sys
s = json.load(sys.stdin)
if len(sys.argv) > 1:
    if sys.argv[1] not in s:
        sys.exit("no section %r; sections: %s" % (sys.argv[1], " ".join(s)))
    s = s[sys.argv[1]]
print(json.dumps(s, indent=2, ensure_ascii=False))' "${@:2}"
  ;;
edit)
  ramfile
  sudo systemd-creds decrypt --name="$NAME" "$CRED" - > "$TMP"
  while :; do
    "${EDITOR:-nano}" "$TMP"
    python3 -c 'import json, sys; json.load(open(sys.argv[1]))' "$TMP" && break
    read -rp "Not valid JSON. Edit again? [Y/n] " a
    [[ $a == [nN]* ]] && { echo "Not saved."; exit 1; }
  done
  encrypt "$TMP"
  sudo systemctl restart $UNIT
  echo "Saved and restarted $UNIT"
  ;;
run)
  shift
  sudo systemd-run --quiet --pipe --wait --collect --uid="$(id -u)" --gid="$(id -g)" \
    -p WorkingDirectory="$DIR" -p LoadCredentialEncrypted="$NAME:$CRED" \
    /usr/bin/python3 "$DIR/vbt_map.py" "$@"
  ;;
*)
  sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
  exit 1
  ;;
esac
