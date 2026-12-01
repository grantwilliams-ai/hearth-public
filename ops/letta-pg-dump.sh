#!/bin/bash
# ===========================================================================
# Letta Postgres logical dump (Layer B — consistent, off-site-bound)
# ===========================================================================
# INSTALL TARGET: /mnt/vault/tools/letta-pg-dump.sh   (chmod +x, root-owned)
#
# Writes a CONSISTENT custom-format pg_dump of the live Letta database into
# /mnt/vault/backups/letta/db/. Because that path is under /mnt/vault, the
# nightly Restic job (restic backup /mnt/vault) sweeps the dump OFF-SITE — the
# live pgdata at ~/.letta/.persist/pgdata is outside /mnt/vault and so was
# never captured by Restic. This is the fix.
#
# This job is STANDALONE and ADDITIVE. It does not modify backup-vault.sh or
# the Restic jobs. It is the ONLY database backup: the weekly live-file pgdata
# rsync was retired deliberately once dump-based restore was proven end-to-end.
#
# Why pg_dump (not rsync of pgdata): pg_dump -Fc takes a single transactional
# snapshot, so the archive is consistent-by-construction. A file-level rsync of
# a RUNNING data dir is inconsistent-by-construction.
#
# Publication (OCT 03, 2026-10-03): a dump enters the final namespace
# (letta-<UTC>.dump — what retention, the Hearth's freshness reader and the
# cold-start runbook all select) only private, complete and validated.
# pg_dump writes into a hidden temp in the dump dir itself
# (.letta-<UTC>.partial.<random>, owner-only from its first byte); the
# integrity gate reads that temp; the data is flushed; one same-directory
# rename publishes it. A failure or an interruption at any stage removes THIS
# run's temp and exits non-zero, so no partial or invalid archive ever carries
# a final name. A temp that outlives its run (SIGKILL, power loss) stays
# hidden and is never a candidate; later runs count it and warn, never delete.
#
# Triggered by:
#   - letta-pg-dump.timer (daily ~01:30, a 30-min buffer before 02:00 Restic)
#   - manually: sudo systemctl start letta-pg-dump.service
#   - directly: sudo /mnt/vault/tools/letta-pg-dump.sh
#
# Runs as root (needs docker access). Postgres credentials are read INSIDE the
# container from its own env (POSTGRES_USER / POSTGRES_DB) — no secret ever
# touches the host shell, and none is printed.
#
# Usage:
#   /mnt/vault/tools/letta-pg-dump.sh
# ===========================================================================

set -euo pipefail   # fail LOUD: any error aborts with non-zero exit

# Private from birth: everything this job creates is owner-only. Under the
# service's default UMask (0022) the dump used to be created world-readable
# and chmod-ed to 600 only after pg_dump had finished.
umask 077

CONTAINER="hearth-letta-postgres"
# The dump directory is overridable ONLY so the hermetic harnesses
# (probes/probe_letta_pg_dump_skip_units.py, probe_letta_pg_dump_publish_units.py)
# can point it at a tmp tree; the installed job never sets it and lands in the
# vault path below.
DB_DIR="${LETTA_PG_DUMP_DIR:-/mnt/vault/backups/letta/db}"
KEEP=14                                   # newest N dumps kept locally
TS=$(date -u +%Y%m%dT%H%M%SZ)             # sortable UTC stamp
OUT="$DB_DIR/letta-$TS.dump"

log() {
    echo "[$(date -u '+%F %T')Z] letta-pg-dump: $*"
}

die() {
    echo "[$(date -u '+%F %T')Z] letta-pg-dump: ERROR: $*" >&2
    exit 1
}

warn() {
    echo "[$(date -u '+%F %T')Z] letta-pg-dump: WARNING: $*" >&2
}

# ─── 1. Preconditions ──────────────────────────────────────────────────────
command -v docker >/dev/null 2>&1 || die "docker not found on PATH"

# A stopped Letta is the NORMAL resting state of this machine, not a fault
# (Grant's "Down != broken" ruling, 2026-08-04; the Hearth is an empty
# substrate by design, 0 beings). Before 2026-08-24 this script die()d here,
# so the unit went red every single day — 25 failures in 14 days — which
# trained the eye to ignore `systemctl --failed`. That is the alarm that
# should have surfaced the 2026-08 weekly-backup failure and did not.
# There is nothing to dump when the database is not running: say so plainly
# and exit CLEAN. Report how stale the newest dump is, so the skip is
# informative rather than silent.
#
# But "resting" must be PROVEN, not assumed (Codex review 2026-09-06). The
# earlier `docker inspect … 2>/dev/null | grep -q true`, negated, read every
# non-`true` outcome as resting — an unreachable daemon, a permission failure
# and malformed output all exited 0 and left the unit green while the nightly
# database backup was broken. So: capture inspect's status and its two streams
# separately, and skip only on the two shapes that really are resting.
skip_resting() {
    # $1 = the one-line reason this is a resting state, not a fault.
    local newest age_days
    newest=$(ls -1t "$DB_DIR"/letta-*.dump 2>/dev/null | head -1 || true)
    log "SKIPPED: $1"
    if [ -n "$newest" ]; then
        age_days=$(( ( $(date +%s) - $(stat -c %Y "$newest") ) / 86400 ))
        log "         Newest existing dump: $(basename "$newest") (${age_days} days old)."
    else
        log "         No previous dump exists in $DB_DIR."
    fi
    log "         This is NOT a failure. Start Letta and re-run if you want a fresh dump."
    exit 0
}

inspect_err_file=$(mktemp)
inspect_rc=0
inspect_out=$(docker inspect -f '{{.State.Running}}' "$CONTAINER" \
    2>"$inspect_err_file") || inspect_rc=$?
# The WHOLE of stderr, flattened to one line: docker routinely prints
# housekeeping warnings BEFORE its real error (under systemd as root, an
# unreadable /root/.docker/config.json is the everyday one), and reading only
# the first line classifies on the warning instead of the cause — the resting
# host would go red every night and the operator would be shown the warning.
# Bounded so a chatty daemon cannot fill the journal line.
inspect_err=$(tr '\n' ' ' < "$inspect_err_file" 2>/dev/null | cut -c1-400 || true)
rm -f "$inspect_err_file"
inspect_out=$(printf '%s' "$inspect_out" | tr -d '[:space:]')

if [ "$inspect_rc" -eq 0 ] && [ "$inspect_out" = "true" ]; then
    :   # the database is up — fall through to the dump
elif [ "$inspect_rc" -eq 0 ] && [ "$inspect_out" = "false" ]; then
    skip_resting "$CONTAINER exists but is stopped (normal resting state; nothing to dump)."
elif [ "$inspect_rc" -ne 0 ] \
        && printf '%s' "$inspect_err" | grep -qiE 'no such (object|container)'; then
    # COUPLED TO DOCKER'S WORDING: this matches today's CLI text ("Error: No
    # such object: <name>"). If a future docker rephrases it, the resting host
    # turns red until the pattern is widened — loud, and in the safe direction.
    # Widen the pattern here; never loosen the else branch to cover it.
    # `compose down` REMOVES the containers, so an absent container is this
    # machine's usual cold reading of "Letta is not running".
    skip_resting "$CONTAINER does not exist (compose down removes it; normal resting state)."
else
    die "cannot determine whether $CONTAINER is running — refusing to report" \
        "success: docker inspect exited $inspect_rc, stdout '$inspect_out', stderr '$inspect_err'"
fi

# The dump directory keeps the mode this job has always given it (0755 under
# the service's default umask): its listing holds only stamps and sizes, and
# the Hearth's status reader (scripts/ops_router.py, running as core) must be
# able to stat the dumps. The dumps themselves are 0600.
( umask 022 && mkdir -p "$DB_DIR" )

# ─── 2. A private temp in the dump dir, removed unless published ───────────
# A partial left by an earlier run that could not clean up (SIGKILL, power
# loss) is hidden and never a candidate — and it is not this run's to delete.
# Count it and say so; the operator removes it once no dump is running.
shopt -s nullglob
stale=( "$DB_DIR"/.letta-*.partial.* )
shopt -u nullglob
if [ "${#stale[@]}" -gt 0 ]; then
    warn "${#stale[@]} leftover partial file(s) from an earlier interrupted run" \
         "in $DB_DIR (.letta-*.partial.*) — never restore candidates; NOT removed" \
         "by this run. Remove them by hand when no dump is running."
fi

TMP_OUT=""     # this run's own temp — the ONLY file the cleanup removes
PUBLISHED=0
CHILD=""       # the docker client in flight, while one runs

cleanup() {    # EXIT trap: drop this run's temp unless it was published
    if [ "$PUBLISHED" -eq 0 ] && [ -n "$TMP_OUT" ]; then
        rm -f -- "$TMP_OUT" || true
    fi
}

on_signal() {  # $1 = signal name, $2 = its number
    # Stop the docker client in flight too, then exit 128+N so the unit goes
    # red; the EXIT trap then removes the temp.
    trap '' INT TERM HUP
    if [ -n "$CHILD" ]; then
        kill -TERM "$CHILD" 2>/dev/null || true
    fi
    echo "[$(date -u '+%F %T')Z] letta-pg-dump: ERROR: interrupted by SIG$1 —" \
         "nothing published; removing this run's partial file" >&2
    exit $(( 128 + $2 ))
}

trap cleanup EXIT
trap 'on_signal INT 2' INT
trap 'on_signal TERM 15' TERM
trap 'on_signal HUP 1' HUP

# Same directory as the final name, so publishing is one atomic rename.
TMP_OUT=$(mktemp "$DB_DIR/.letta-$TS.partial.XXXXXX") \
    || die "cannot create a private temporary file in $DB_DIR"

# ─── 3. Consistent custom-format dump → the private temp ───────────────────
# User/DB come from the container's own env (set via .env.letta / env_file);
# they are never expanded on the host. -Fc = compressed, selectively
# restorable (pg_restore --list works; single passages/threads can be
# cherry-picked). --no-owner --no-privileges keeps restore into a scratch
# role/db clean.
#
# The docker client runs as a child this script WAITS on, not in the
# foreground: bash holds a trap until a foreground child exits, so a stop
# signal that reaches only this script would otherwise wait out the whole
# dump. `wait` returns at once on a trapped signal, and on_signal stops the
# child.
log "dumping $CONTAINER → $(basename "$TMP_OUT")" \
    "(private; published as $(basename "$OUT") only after the integrity check)"
docker exec "$CONTAINER" \
    sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --no-owner --no-privileges' \
    > "$TMP_OUT" &
CHILD=$!
dump_rc=0
wait "$CHILD" || dump_rc=$?
CHILD=""
if [ "$dump_rc" -ne 0 ]; then
    die "pg_dump failed (exit $dump_rc) — nothing published; this run's partial file removed"
fi
if [ ! -s "$TMP_OUT" ]; then
    die "pg_dump produced an empty archive — nothing published"
fi

# ─── 4. Integrity gate on the FRESH temp ───────────────────────────────────
# Pipe the dump back through the container's own pg_restore --list (reads the
# archive TOC only; no DB write, no creds). A corrupt/empty/truncated dump
# fails here and aborts the job, so a bad archive never silently ships.
# Redirection order matters: `2>&1 >/dev/null` captures pg_restore's stderr
# into $err while discarding the TOC listing on stdout — a clean archive
# yields empty $err and passes; a bad one surfaces the real reason. (Do NOT
# pass `-` as the file arg: pg_restore reads stdin by default and would try to
# open a literal file named "-", false-failing a perfectly good dump.)
# This check reads the archive's table of contents (seconds), so it stays a
# foreground step: a stop signal that reaches only this script is acted on as
# soon as it returns — still before anything is published. Keep the `<` ON
# the docker command if this ever moves into the background: a background
# job's stdin defaults to /dev/null, which would fail every good dump.
if ! err=$(docker exec -i "$CONTAINER" pg_restore --list < "$TMP_OUT" 2>&1 >/dev/null); then
    die "integrity check failed — nothing published; $(basename "$TMP_OUT")" \
        "is not a readable pg_restore archive: $err"
fi

# ─── 5. Publish: flush, then ONE atomic rename to the final name ───────────
# Flush the archive's data first, so a power cut just after the rename cannot
# leave a final-named file whose blocks never reached the disk. The temp sits
# in $DB_DIR itself, so mv is a same-filesystem rename(2): the final name
# appears complete or not at all. -n never replaces an existing dump (two runs
# in one second); some mv builds report that skip with exit 0, so the outcome
# is verified rather than trusted.
sync -- "$TMP_OUT" || die "could not flush $(basename "$TMP_OUT") to disk — nothing published"
mv_err=$(mv -n -- "$TMP_OUT" "$OUT" 2>&1) || true
if [ -e "$TMP_OUT" ] || [ ! -f "$OUT" ]; then
    die "could not publish $(basename "$OUT") — it already exists or the rename" \
        "failed — nothing published${mv_err:+: $mv_err}"
fi
PUBLISHED=1
# Make the rename itself durable. If that cannot be confirmed, a crash could
# still undo the rename, so this run is NOT a success: no "dump OK", no
# retention, non-zero exit. The archive is complete and validated, so it stays
# where it is (PUBLISHED=1 keeps the cleanup off it), as does every earlier
# dump.
if ! sync -- "$DB_DIR"; then
    die "$(basename "$OUT") is complete, validated and in place, but flushing its" \
        "directory entry failed, so its publication could not be confirmed durable" \
        "(a crash could still undo the rename) — not reporting success; retention" \
        "skipped; every earlier dump kept"
fi

# ─── 6. Report (metadata only — NEVER dump contents) ───────────────────────
SIZE=$(stat -c '%s' "$OUT")
SHA=$(sha256sum "$OUT" | cut -d' ' -f1)
log "dump OK"
log "  path:   $OUT"
log "  bytes:  $SIZE"
log "  sha256: $SHA"

# ─── 7. Local retention: keep newest $KEEP, delete older ───────────────────
# Off-site TIERED retention (daily/weekly/monthly) is handled by the existing
# Restic --keep policy in restic-backup.service — NOT reimplemented here. This
# only bounds local disk under /mnt/vault/backups/letta/db/.
# Filenames embed a sortable UTC stamp, so a name sort is a time sort. Only
# final names match (`letta-*.dump`): a hidden `.letta-*.partial.*` never does.
# Retention runs only after a successful publish, and never prunes the dump
# this run just published — a clock that once ran ahead leaves names that
# sort above tonight's.
mapfile -t ALL < <(ls -1 "$DB_DIR"/letta-*.dump 2>/dev/null | sort -r)
if [ "${#ALL[@]}" -gt "$KEEP" ]; then
    for old in "${ALL[@]:$KEEP}"; do
        if [ "$old" = "$OUT" ]; then
            continue
        fi
        log "pruning old dump: $(basename "$old")"
        rm -f "$old"
    done
fi

log "complete ($(date -u '+%F %T')Z)"
