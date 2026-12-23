#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Per-session lease for `tan flash --raw` / `tan reset` (tan-cli#1457).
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
# A bench flow that must keep the place reserved from start to finish, and only needs the
# lease for one reset/raw step, HOLDS it first and ADOPTS it later (tan-cli#1646):
#
#   eval "$(scripts/bench/tan-lease.sh hold e1m-aen-evk-02)"            # sets TAN_HOLD_NONCE
#   ...read the board...
#   eval "$(scripts/bench/tan-lease.sh acquire --adopt e1m-aen-evk-02)" # sets TAN_LEASE_NONCE
#   JLINK_RUN_PLACE=e1m-aen-evk-02 tan reset ...
#   scripts/bench/tan-lease.sh release e1m-aen-evk-02   # removes the adopted lease only
#   scripts/bench/tan-lease.sh release e1m-aen-evk-02   # releases the hold and the place
#
# `hold` acquires the place and writes a 0600 hold record with a random hold nonce (kept by
# the session in TAN_HOLD_NONCE) and the `changed:` value. `acquire --adopt` leases the place
# without a release only when TAN_HOLD_NONCE matches that record, the record's `changed:` is
# still labgrid's, and labgrid names this `<host>/<user>` as the single holder -- all from ONE
# `labgrid-client show`. A place held with a plain `labgrid-client acquire` has no hold record
# and can never be adopted. Plain `acquire` refuses any already-acquired place.
#
# labgrid refuses a place while one of its resources is missing, for example an unplugged
# serial adapter. `acquire --allow-unmatched` takes the place without it (tan-cli#1707). The
# option changes nothing else: a place that somebody holds stays refused, and tan checks the
# lease, the holder and the debug probe as before.
#
# The lease directory is fixed (~/.cache/alplab-leases): tan reads the same path, so an
# override here would only produce leases tan ignores.
#
# Needs labgrid-client on PATH (it is the acquiring user's own tool; tan itself runs a
# labgrid-client resolved from fixed directories). LG_COORDINATOR must be set for it.
set -euo pipefail

usage() { echo "usage: $0 hold <place> | acquire [--adopt | --allow-unmatched] <place> | release <place>" >&2; exit 2; }

cmd="${1:-}"
[ $# -gt 0 ] && shift
adopt=0
allow_unmatched=0
if [ "$cmd" = acquire ]; then
    # One or the other: `--adopt` acquires nothing, so it has no missing resource to allow.
    case "${1:-}" in
        --adopt) adopt=1; shift ;;
        --allow-unmatched) allow_unmatched=1; shift ;;
    esac
fi
[ $# -eq 1 ] || usage
place="$1"
case "$cmd" in hold|acquire|release) ;; *) usage ;; esac
[[ "$place" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "tan-lease: bad place name '$place'" >&2; exit 2; }

dir="$HOME/.cache/alplab-leases"
file="$dir/$place.lease"
holdfile="$dir/$place.hold"

# One `labgrid-client show`: its stdout, CRs dropped. stderr is shown only when it fails.
show_place() {
    local out errfile rc=0
    errfile="$(mktemp "${TMPDIR:-/tmp}/tan-lease.XXXXXX")" || return 1
    out="$(labgrid-client -p "$place" show 2>"$errfile")" || rc=$?
    if [ "$rc" != 0 ]; then
        echo "tan-lease: \`labgrid-client -p $place show\` failed (exit $rc): $(cat "$errfile")" >&2
        rm -f "$errfile"
        return 1
    fi
    rm -f "$errfile"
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
# The value of `<key>=` in record file $1.
record_value() {
    sed -n "s/^$2=//p" "$1"
}
# Whether record $1's single `<key>=` value equals $3. Compared in the shell, so a nonce
# never reaches an external command's argv (where `ps` would show it).
record_has() {
    local value
    value="$(record_value "$1" "$2")"
    [ -n "$3" ] && [ "$value" = "$3" ]
}
new_nonce() {
    head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'
}
# Write stdin to $1 as a new 0600 file; never overwrites (also refuses a planted symlink).
write_new() {
    set -o noclobber
    cat > "$1" || return 1
    set +o noclobber
    chmod 600 "$1"
}
prepare_dir() {
    umask 077
    mkdir -p "$dir"
    chmod 700 "$dir"
}
# Acquire the place, then read its single `changed:` from one show; release it on failure.
# Accepted race (tan-cli#1646 review): between the acquire, the show and the record write,
# another session of the SAME user could release and re-acquire the place. The record would
# then name that session's `changed:`; tan's lease check still binds to the holder and that
# value, and a release/re-acquire by anyone after the write makes the record stale.
acquire_place() {
    local show errfile missing rc=0
    # Explicit `|| return`: `set -e` does not apply inside a function called from `||`.
    errfile="$(mktemp "${TMPDIR:-/tmp}/tan-lease.XXXXXX")" || return 1
    if [ "$allow_unmatched" = 1 ]; then
        labgrid-client -p "$place" acquire --allow-unmatched >&2 2>"$errfile" || rc=$?
    else
        labgrid-client -p "$place" acquire >&2 2>"$errfile" || rc=$?
    fi
    cat "$errfile" >&2
    # labgrid names the first missing resource only.
    missing="$(tr -d '\r' < "$errfile" | sed -n 's/^.*Match \(.*\) has no matching remote resource.*$/\1/p')"
    rm -f "$errfile"
    if [ "$rc" != 0 ]; then
        [ -z "$missing" ] || echo "tan-lease: $place was not leased, because its resource '$missing' is missing. Connect it, or run \`tan-lease.sh acquire --allow-unmatched $place\` to take the place without it." >&2
        return 1
    fi
    if ! show="$(show_place)"; then
        labgrid-client -p "$place" release >&2 || true
        return 1
    fi
    changed="$(printf '%s\n' "$show" | field_values changed)"
    single "$changed" || {
        echo "tan-lease: labgrid reports no single 'changed:' value for $place; not writing a record tan could not bind to this acquisition" >&2
        labgrid-client -p "$place" release >&2 || true
        return 1
    }
}

changed=""
case "$cmd" in
hold)
    [ ! -e "$holdfile" ] || { echo "tan-lease: $holdfile exists -- $place is already held by a session, or run release first" >&2; exit 1; }
    prepare_dir
    # Acquire first: a refused acquire (the place is held by anyone) writes no record.
    acquire_place || exit 1
    hold_nonce="$(new_nonce)"
    printf 'place=%s\nhold_nonce=%s\nchanged=%s\n' "$place" "$hold_nonce" "$changed" \
        | write_new "$holdfile" || { labgrid-client -p "$place" release >&2 || true; exit 1; }
    echo "export TAN_HOLD_NONCE=$hold_nonce"
    ;;
acquire)
    [ ! -e "$file" ] || { echo "tan-lease: $file exists -- another session holds $place, or run release first" >&2; exit 1; }
    prepare_dir
    if [ "$adopt" = 1 ]; then
        hold_nonce="${TAN_HOLD_NONCE:-}"
        [[ "$hold_nonce" =~ ^[0-9a-f]{48}$ ]] \
            || { echo "tan-lease: TAN_HOLD_NONCE is not set to a hold nonce -- only a place this shell took with \`tan-lease.sh hold $place\` can be adopted" >&2; exit 1; }
        { [ -f "$holdfile" ] && [ ! -L "$holdfile" ]; } \
            || { echo "tan-lease: no hold record for $place ($holdfile) -- a plain labgrid-client acquire can never be adopted" >&2; exit 1; }
        if ! record_has "$holdfile" place "$place" \
            || ! record_has "$holdfile" hold_nonce "$hold_nonce"; then
            echo "tan-lease: TAN_HOLD_NONCE in this shell is not the nonce of $place's hold -- not yours to adopt" >&2
            exit 1
        fi
        held_changed="$(record_value "$holdfile" changed)"
        # tan compares the holder against socket.gethostname() + the real uid's name.
        me="$(uname -n)/$(id -urn)"
        show="$(show_place)" || exit 1
        holder="$(printf '%s\n' "$show" | field_values acquired)"
        changed="$(printf '%s\n' "$show" | field_values changed)"
        if ! single "$holder" || [ "$holder" != "$me" ]; then
            echo "tan-lease: $place is acquired by '$(printf '%s' "$holder" | tr '\n' ' ')', not $me -- refusing to adopt it" >&2
            exit 1
        fi
        if ! single "$changed" || [ "$changed" != "$held_changed" ]; then
            echo "tan-lease: $place's labgrid 'changed:' is '$(printf '%s' "$changed" | tr '\n' ' ')', not '$held_changed' from the hold -- the place was released or re-acquired since; refusing to adopt it" >&2
            exit 1
        fi
        echo "tan-lease: adopting $place from this shell's hold, without a release" >&2
    else
        # If the place is already acquired (by anyone), `acquire` fails and no lease is written.
        acquire_place || exit 1
    fi
    nonce="$(new_nonce)"
    {
        printf 'place=%s\nnonce=%s\nchanged=%s\n' "$place" "$nonce" "$changed"
        [ "$adopt" = 0 ] || printf 'adopted=1\n'
    } | write_new "$file" || {
        # A lease we could not write: give back a place this run acquired, never a held one.
        [ "$adopt" = 1 ] || labgrid-client -p "$place" release >&2 || true
        exit 1
    }
    echo "export TAN_LEASE_NONCE=$nonce"
    ;;
release)
    # The lease first: an adopted lease sits on top of a hold and is released before it.
    if [ -f "$file" ] && [ ! -L "$file" ]; then
        record_has "$file" nonce "${TAN_LEASE_NONCE:-}" \
            || { echo "tan-lease: TAN_LEASE_NONCE in this shell is not the nonce of $place's lease -- not yours to release" >&2; exit 1; }
        if record_has "$file" adopted 1; then
            rm -f "$file"
            echo "tan-lease: removed the adopted lease on $place; the place stays held -- run release again to release the hold" >&2
        else
            rm -f "$file"
            labgrid-client -p "$place" release >&2
        fi
    elif [ -f "$holdfile" ] && [ ! -L "$holdfile" ]; then
        { record_has "$holdfile" place "$place" && record_has "$holdfile" hold_nonce "${TAN_HOLD_NONCE:-}"; } \
            || { echo "tan-lease: TAN_HOLD_NONCE in this shell is not the nonce of $place's hold -- not yours to release" >&2; exit 1; }
        rm -f "$holdfile"
        labgrid-client -p "$place" release >&2
    else
        echo "tan-lease: no lease or hold for $place" >&2
        exit 1
    fi
    ;;
esac
