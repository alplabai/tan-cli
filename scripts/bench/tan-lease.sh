#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Per-session lease for `tan flash --raw` (tan-cli#1457).
#
# labgrid names the holder of a place `<host>/<user>`, and every session of one user on a
# shared host has the same name, so "the place is acquired by me" does not say that THIS
# session acquired it. This helper acquires the place and records, in a 0600 lease file, a
# random nonce AND the place's labgrid `changed:` timestamp (labgrid 26.0 updates it on every
# acquire/release). The session keeps the same nonce in TAN_LEASE_NONCE. `tan flash --raw`
# refuses unless the nonce matches AND the recorded `changed:` still equals labgrid's, so a
# session that never ran `acquire` here (but shares the user), and a lease left over from an
# earlier acquisition, are both refused.
#
#   eval "$(scripts/bench/tan-lease.sh acquire e1m-aen-evk-02)"   # sets TAN_LEASE_NONCE in THIS shell
#   JLINK_RUN_PLACE=e1m-aen-evk-02 tan flash --raw ... --confirm
#   scripts/bench/tan-lease.sh release e1m-aen-evk-02
#
# Plain `acquire` refuses a place that is already acquired, by anyone (labgrid's own acquire
# refuses it). A session that already holds the place with its own `labgrid-client acquire`
# can lease it without releasing it first (tan-cli#1646) by proving which acquisition it made:
#
#   labgrid-client -p e1m-aen-evk-02 acquire
#   changed="$(labgrid-client -p e1m-aen-evk-02 show | sed -n 's/^  changed: //p')"   # right after
#   ...
#   eval "$(scripts/bench/tan-lease.sh acquire --adopt "$changed" e1m-aen-evk-02)"
#
# `--adopt` leases the place only when, in ONE `labgrid-client show`, the single holder is
# this `<host>/<user>` AND the single `changed:` equals the recorded value -- i.e. nobody has
# released or re-acquired the place since this session acquired it. An adopted lease records
# `adopted=1`; `release` then removes the lease only and leaves the labgrid place acquired,
# for the session that acquired it to release.
#
# The lease directory is fixed (~/.cache/alplab-leases): tan reads the same path, so an
# override here would only produce leases tan ignores.
#
# Needs labgrid-client on PATH (it is the acquiring user's own tool; tan itself runs a
# labgrid-client resolved from fixed directories). LG_COORDINATOR must be set for it.
set -euo pipefail

usage() { echo "usage: $0 acquire [--adopt <changed>] <place> | release <place>" >&2; exit 2; }

cmd="${1:-}"
[ $# -gt 0 ] && shift
adopt=0; proof=""
if [ "$cmd" = acquire ] && [ "${1:-}" = --adopt ]; then
    [ $# -eq 3 ] || usage
    adopt=1; proof="$2"; shift 2
fi
[ $# -eq 1 ] || usage
place="$1"
case "$cmd" in acquire|release) ;; *) usage ;; esac
[[ "$place" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "tan-lease: bad place name '$place'" >&2; exit 2; }

dir="$HOME/.cache/alplab-leases"
file="$dir/$place.lease"

# One `labgrid-client show`, CRs dropped; fails with a `tan-lease:` message naming the cause.
show_place() {
    local out
    if ! out="$(labgrid-client -p "$place" show 2>&1)"; then
        echo "tan-lease: \`labgrid-client -p $place show\` failed: $out" >&2
        return 1
    fi
    printf '%s\n' "$out" | tr -d '\r'
}
# Distinct, trimmed values of `  <field>:` in show text on stdin (as tan's raw_write reads them).
field_values() {
    sed -n "s/^  $1:[[:space:]]*//p" | sed 's/[[:space:]]*$//' | sort -u
}
# True when $1 is exactly one non-empty line (no `wc -l`: BSD pads its count).
single() {
    case "$1" in '' | *$'\n'*) return 1 ;; esac
}
trim() {
    local s="${1//$'\r'/}"
    s="${s#"${s%%[![:space:]]*}"}"
    printf '%s' "${s%"${s##*[![:space:]]}"}"
}

if [ "$cmd" = acquire ]; then
    [ ! -e "$file" ] || { echo "tan-lease: $file exists -- another session holds $place, or run release first" >&2; exit 1; }
    umask 077
    mkdir -p "$dir"
    chmod 700 "$dir"
    if [ "$adopt" = 1 ]; then
        proof="$(trim "$proof")"
        [ -n "$proof" ] || { echo "tan-lease: --adopt needs the 'changed:' value your own acquire produced" >&2; exit 2; }
        # tan compares the holder against socket.gethostname() + the real uid's name.
        me="$(uname -n)/$(id -urn)"
        show="$(show_place)" || exit 1
        holder="$(printf '%s\n' "$show" | field_values acquired)"
        changed="$(printf '%s\n' "$show" | field_values changed)"
        if ! single "$holder" || [ "$holder" != "$me" ]; then
            echo "tan-lease: $place is acquired by '$(printf '%s' "$holder" | tr '\n' ' ')', not $me -- refusing to adopt it" >&2
            exit 1
        fi
        if ! single "$changed" || [ "$changed" != "$proof" ]; then
            echo "tan-lease: $place's labgrid 'changed:' is '$(printf '%s' "$changed" | tr '\n' ' ')', not '$proof' -- this is not the acquisition you made; refusing to adopt it" >&2
            exit 1
        fi
        echo "tan-lease: adopting $place, acquired by $me at $changed, without a release" >&2
    else
        # Acquire first: a refused acquire must not leave a lease behind. If the place was
        # already acquired (by anyone), `acquire` fails here and no lease is written.
        labgrid-client -p "$place" acquire >&2
        show="$(show_place)" || { labgrid-client -p "$place" release >&2 || true; exit 1; }
        changed="$(printf '%s\n' "$show" | field_values changed)"
        single "$changed" || {
            echo "tan-lease: labgrid reports no single 'changed:' value for $place; not writing a lease tan could not bind to this acquisition" >&2
            labgrid-client -p "$place" release >&2 || true
            exit 1
        }
    fi
    nonce="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    set -o noclobber   # never overwrite a lease (also refuses a pre-planted symlink target)
    {
        printf 'place=%s\nnonce=%s\nchanged=%s\n' "$place" "$nonce" "$changed"
        [ "$adopt" = 0 ] || printf 'adopted=1\n'
    } > "$file"
    set +o noclobber
    chmod 600 "$file"
    echo "export TAN_LEASE_NONCE=$nonce"
else
    [ -f "$file" ] || { echo "tan-lease: no lease for $place" >&2; exit 1; }
    grep -qxF "nonce=${TAN_LEASE_NONCE:-no-nonce}" "$file" \
        || { echo "tan-lease: TAN_LEASE_NONCE in this shell is not the nonce of $place's lease -- not yours to release" >&2; exit 1; }
    if grep -qxF "adopted=1" "$file"; then
        rm -f "$file"
        echo "tan-lease: removed the adopted lease on $place; the labgrid place stays acquired -- release it from the session that acquired it" >&2
    else
        rm -f "$file"
        labgrid-client -p "$place" release >&2
    fi
fi
