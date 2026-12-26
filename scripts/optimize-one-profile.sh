#!/usr/bin/env bash
#
# optimize-one-profile.sh — wrapper seguro sobre `hermes sessions optimize-storage`
# para UN solo perfil de Hermes.
#
# Uso:
#   scripts/optimize-one-profile.sh <perfil> [--allow-large-profile] [--no-vacuum]
#                                   [--backup-dir DIR]
#
# Perfiles grandes (lista en SRVAULT_LARGE_PROFILES, comas; defecto: raiz) exigen
# --allow-large-profile.
#
# Se NIEGA (exit != 0, mensaje claro) si:
#   - hay un gateway vivo para el perfil (`--profile <perfil> gateway run`,
#     `HERMES_HOME` del perfil con `gateway run`, o gateway.lock con pid vivo)
#   - `state.db-wal` no esta vacio (size > 0) o hay `state.db-journal`
#   - algun proceso mantiene abierto state.db / -wal / -shm (fuser)
#
# Codigos de salida: 0 ok; 1 verificacion/optimize fallo; 2 uso/argumentos;
#   10 perfil grande sin --allow-large-profile; 11 gateway vivo;
#   12 WAL/journal no vacio; 13 state.db abierto por otro proceso.
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERMES_ROOT="${SRVAULT_HERMES_HOME:-$HOME/.hermes}"
VAULT_ROOT="${SRVAULT_HOME:-$HOME/.session-vault}"

usage() {
  cat >&2 <<'EOF'
Uso: optimize-one-profile.sh <perfil> [--allow-large-profile] [--no-vacuum] [--backup-dir DIR]

  <perfil>              nombre del perfil (p. ej. video) o "raiz" para el perfil raiz (~/.hermes)
  --allow-large-profile necesario para los perfiles de SRVAULT_LARGE_PROFILES (defecto: raiz)
  --no-vacuum           pasa --no-vacuum a `hermes sessions optimize-storage`
  --backup-dir DIR      directorio del backup (defecto: ~/.session-vault/backups)

Entorno: SRVAULT_HERMES_HOME (defecto ~/.hermes), SRVAULT_HOME (defecto ~/.session-vault)
EOF
}

PROFILE=""
ALLOW_LARGE=0
NO_VACUUM=0
BACKUP_DIR="$VAULT_ROOT/backups"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --allow-large-profile) ALLOW_LARGE=1; shift ;;
    --no-vacuum) NO_VACUUM=1; shift ;;
    --backup-dir)
      [[ $# -ge 2 ]] || { echo "ERROR: --backup-dir requiere un directorio" >&2; exit 2; }
      BACKUP_DIR="$2"; shift 2 ;;
    --backup-dir=*) BACKUP_DIR="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: opcion desconocida: $1" >&2; usage; exit 2 ;;
    *)
      if [[ -n "$PROFILE" ]]; then
        echo "ERROR: solo se acepta UN perfil (ya se paso '$PROFILE', sobra '$1')" >&2
        exit 2
      fi
      PROFILE="$1"; shift ;;
  esac
done

if [[ -z "$PROFILE" ]]; then
  echo "ERROR: falta el perfil" >&2
  usage
  exit 2
fi

case "$PROFILE" in
  raiz|root|@root) PROFILE_LABEL="raiz"; IS_ROOT=1 ;;
  *) PROFILE_LABEL="$PROFILE"; IS_ROOT=0 ;;
esac

# --- Guard: perfiles grandes -------------------------------------------------
# Lista configurable (comas). Defecto: raiz. Ej.: SRVAULT_LARGE_PROFILES="perfilA,perfilB"
LARGE_PROFILES="${SRVAULT_LARGE_PROFILES:-raiz}"
case ",$LARGE_PROFILES," in
  *",$PROFILE_LABEL,"*)
    if [[ "$ALLOW_LARGE" -ne 1 ]]; then
      echo "REFUSED: '$PROFILE_LABEL' es un perfil grande; re-ejecuta con --allow-large-profile (y el gateway parado)." >&2
      exit 10
    fi ;;
esac

if [[ "$IS_ROOT" -eq 1 ]]; then
  PROFILE_HOME="$HERMES_ROOT"
  DB="$HERMES_ROOT/state.db"
  SRCVAULT_PROFILE="root"
else
  PROFILE_HOME="$HERMES_ROOT/profiles/$PROFILE_LABEL"
  DB="$PROFILE_HOME/state.db"
  SRCVAULT_PROFILE="$PROFILE_LABEL"
fi

if [[ ! -f "$DB" ]]; then
  echo "ERROR: no existe la base del perfil: $DB" >&2
  exit 2
fi
WAL="${DB}-wal"
SHM="${DB}-shm"
JOURNAL="${DB}-journal"

# --- Guard: gateway vivo -----------------------------------------------------
# (a) `--profile <perfil> gateway run` en /proc, o gateway run con HERMES_HOME del perfil
gateway_pids=()
for c in /proc/[0-9]*/cmdline; do
  [[ -r "$c" ]] || continue
  pid="${c#/proc/}"; pid="${pid%/cmdline}"
  [[ "$pid" == "$$" || "$pid" == "$PPID" ]] && continue
  mapfile -d '' -t argv < "$c" 2>/dev/null || continue
  [[ ${#argv[@]} -gt 0 ]] || continue
  has_gw=0
  for ((i=0; i<${#argv[@]}-1; i++)); do
    if [[ "${argv[$i]}" == "gateway" && "${argv[$((i+1))]}" == "run" ]]; then has_gw=1; break; fi
  done
  [[ "$has_gw" -eq 1 ]] || continue
  matched=0
  if [[ "$IS_ROOT" -eq 1 ]]; then
    for ((i=0; i<${#argv[@]}; i++)); do
      if [[ "${argv[$i]}" == "--profile" ]]; then
        [[ "${argv[$((i+1))]:-}" == "root" || "${argv[$((i+1))]:-}" == "raiz" ]] && matched=1
      elif [[ "${argv[$i]}" == --profile=root || "${argv[$i]}" == --profile=raiz ]]; then
        matched=1
      fi
    done
    if [[ "$matched" -eq 0 ]]; then
      envhome="$(tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | sed -n 's/^HERMES_HOME=//p' | head -1 || true)"
      [[ "$envhome" == "$HERMES_ROOT" ]] && matched=1
    fi
  else
    for ((i=0; i<${#argv[@]}; i++)); do
      if [[ "${argv[$i]}" == "--profile" ]]; then
        [[ "${argv[$((i+1))]:-}" == "$PROFILE_LABEL" ]] && matched=1
      elif [[ "${argv[$i]}" == "--profile=$PROFILE_LABEL" ]]; then
        matched=1
      fi
    done
    if [[ "$matched" -eq 0 ]]; then
      envhome="$(tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | sed -n 's/^HERMES_HOME=//p' | head -1 || true)"
      [[ "$envhome" == "$PROFILE_HOME" ]] && matched=1
    fi
  fi
  [[ "$matched" -eq 1 ]] && gateway_pids+=("$pid")
done

if [[ ${#gateway_pids[@]} -gt 0 ]]; then
  echo "REFUSED: hay gateway vivo para '$PROFILE_LABEL' (pid ${gateway_pids[*]}); para el gateway primero." >&2
  exit 11
fi

# (b) gateway.lock con pid vivo (cubre gateways lanzados sin --profile)
LOCK="$PROFILE_HOME/gateway.lock"
if [[ -f "$LOCK" ]]; then
  lock_pid="$(python3 - "$LOCK" <<'PY' 2>/dev/null || true
import json,sys
try:
    print(json.load(open(sys.argv[1])).get("pid") or "")
except Exception:
    pass
PY
)"
  if [[ -n "$lock_pid" && "$lock_pid" =~ ^[0-9]+$ && "$lock_pid" != "$$" && -d "/proc/$lock_pid" ]]; then
    echo "REFUSED: gateway.lock de '$PROFILE_LABEL' tiene pid vivo $lock_pid ($LOCK); para el gateway primero." >&2
    exit 11
  fi
fi

# --- Guard: WAL / journal no vacios -----------------------------------------
if [[ -f "$WAL" ]]; then
  wal_size="$(stat -c %s "$WAL")"
  if [[ "$wal_size" -gt 0 ]]; then
    echo "REFUSED: state.db-wal de '$PROFILE_LABEL' no esta vacio (${wal_size} bytes): $WAL. Para el gateway y deja que haga checkpoint, o haz checkpoint con sqlite3." >&2
    exit 12
  fi
fi
if [[ -f "$JOURNAL" ]]; then
  j_size="$(stat -c %s "$JOURNAL")"
  if [[ "$j_size" -gt 0 ]]; then
    echo "REFUSED: state.db-journal de '$PROFILE_LABEL' no esta vacio (${j_size} bytes): $JOURNAL." >&2
    exit 12
  fi
fi

# --- Guard: otros procesos con la base abierta -------------------------------
holders=""
if command -v fuser >/dev/null 2>&1; then
  holders="$(fuser "$DB" "$WAL" "$SHM" 2>/dev/null | tr -s ' ' | sed 's/^ *//;s/ *$//' || true)"
  if [[ -n "$holders" ]]; then
    echo "REFUSED: state.db de '$PROFILE_LABEL' abierto por otro(s) proceso(s): $holders" >&2
    exit 13
  fi
else
  echo "WARN: fuser no disponible; se omite la comprobacion de holders (Hermes re-comprueba igualmente)." >&2
fi

# --- Backup online previo ----------------------------------------------------
mkdir -p "$BACKUP_DIR"
epoch="$(date +%s)"
BACKUP="$BACKUP_DIR/${PROFILE_LABEL}-state.db-${epoch}.sqlite3"
if [[ -e "$BACKUP" ]]; then
  sleep 1
  epoch="$(date +%s)"
  BACKUP="$BACKUP_DIR/${PROFILE_LABEL}-state.db-${epoch}.sqlite3"
fi
if [[ -e "$BACKUP" ]]; then
  echo "ERROR: el backup ya existe: $BACKUP" >&2
  exit 2
fi
echo "[optimize] backup online (sqlite3 mode=ro .backup) -> $BACKUP" >&2
sqlite3 "file:${DB}?mode=ro" ".timeout 5000" ".backup '${BACKUP}'"
if [[ ! -s "$BACKUP" ]]; then
  echo "ERROR: el backup no se ha creado o esta vacio: $BACKUP" >&2
  exit 1
fi
if [[ ! "$(sqlite3 "file:${BACKUP}?mode=ro" 'PRAGMA integrity_check;' 2>&1)" == "ok" ]]; then
  echo "ERROR: el backup falla integrity_check: $BACKUP" >&2
  exit 1
fi
backup_sha="$(sha256sum "$BACKUP" | awk '{print $1}')"
backup_bytes="$(stat -c %s "$BACKUP")"

# --- Medicion ANTES ----------------------------------------------------------
bytes_before="$(stat -c %s "$DB")"
wal_before=0; [[ -f "$WAL" ]] && wal_before="$(stat -c %s "$WAL")"
sha_before="$(sha256sum "$DB" | awk '{print $1}')"
mapfile -t before_counts < <(sqlite3 "file:${DB}?mode=ro" "SELECT count(*) FROM sessions; SELECT count(*) FROM messages;")
sessions_before="${before_counts[0]:-0}"
messages_before="${before_counts[1]:-0}"
if [[ "$sessions_before" =~ ^[0-9]+$ && "$messages_before" =~ ^[0-9]+$ ]]; then :; else echo "ERROR: no se pudieron leer counts antes" >&2; exit 1; fi
mapfile -t backup_counts < <(sqlite3 "file:${BACKUP}?mode=ro" "SELECT count(*) FROM sessions; SELECT count(*) FROM messages;")
backup_counts_ok=false
if [[ "${backup_counts[0]:-}" == "$sessions_before" && "${backup_counts[1]:-}" == "$messages_before" ]]; then backup_counts_ok=true; fi

doctor_before="$(cd "$REPO_ROOT" && SRVAULT_HERMES_HOME="$HERMES_ROOT" python3 -m srcvault doctor --agent hermes --profile "$SRCVAULT_PROFILE" 2>&1)" || true
echo "[optimize] antes: bytes=$bytes_before wal=$wal_before sessions=$sessions_before messages=$messages_before sha256=$sha_before" >&2

# --- optimize-storage --------------------------------------------------------
opt_args=(sessions optimize-storage --yes)
[[ "$NO_VACUUM" -eq 1 ]] && opt_args+=(--no-vacuum)
set +e
opt_out="$(cd "$PROFILE_HOME" && HERMES_HOME="$PROFILE_HOME" hermes "${opt_args[@]}" 2>&1)"
opt_rc=$?
set -e
echo "[optimize] hermes ${opt_args[*]} (HERMES_HOME=$PROFILE_HOME) rc=$opt_rc" >&2
printf '%s\n' "$opt_out" | sed 's/^/[optimize]   /' >&2

# --- Medicion DESPUES --------------------------------------------------------
bytes_after="$(stat -c %s "$DB")"
wal_after=0; [[ -f "$WAL" ]] && wal_after="$(stat -c %s "$WAL")"
sha_after="$(sha256sum "$DB" | awk '{print $1}')"
mapfile -t after_counts < <(sqlite3 "file:${DB}?mode=ro" "SELECT count(*) FROM sessions; SELECT count(*) FROM messages;")
sessions_after="${after_counts[0]:-NA}"
messages_after="${after_counts[1]:-NA}"
integrity="$(sqlite3 "file:${DB}?mode=ro" 'PRAGMA integrity_check;' 2>&1 || true)"
fk="$(sqlite3 "file:${DB}?mode=ro" 'PRAGMA foreign_key_check;' 2>&1 || true)"
doctor_after="$(cd "$REPO_ROOT" && SRVAULT_HERMES_HOME="$HERMES_ROOT" python3 -m srcvault doctor --agent hermes --profile "$SRCVAULT_PROFILE" 2>&1)" || true
echo "[optimize] despues: bytes=$bytes_after wal=$wal_after sessions=$sessions_after messages=$messages_after sha256=$sha_after integrity=$integrity fk=${fk:-<vacio>}" >&2

# --- Veredicto + JSON --------------------------------------------------------
OK=1
[[ "$opt_rc" -eq 0 ]] || OK=0
[[ "$integrity" == "ok" ]] || OK=0
[[ -z "$fk" ]] || OK=0
[[ "$sessions_before" == "$sessions_after" ]] || OK=0
[[ "$messages_before" == "$messages_after" ]] || OK=0
[[ "$backup_counts_ok" == "true" ]] || OK=0

export N4_PROFILE="$PROFILE_LABEL" N4_DB="$DB" N4_BACKUP="$BACKUP" \
  N4_BACKUP_SHA="$backup_sha" N4_BACKUP_BYTES="$backup_bytes" N4_BACKUP_COUNTS_OK="$backup_counts_ok" \
  N4_BYTES_BEFORE="$bytes_before" N4_BYTES_AFTER="$bytes_after" \
  N4_WAL_BEFORE="$wal_before" N4_WAL_AFTER="$wal_after" \
  N4_SESSIONS_BEFORE="$sessions_before" N4_SESSIONS_AFTER="$sessions_after" \
  N4_MESSAGES_BEFORE="$messages_before" N4_MESSAGES_AFTER="$messages_after" \
  N4_SHA_BEFORE="$sha_before" N4_SHA_AFTER="$sha_after" \
  N4_INTEGRITY="$integrity" N4_FK="$fk" N4_OPT_RC="$opt_rc" N4_OPT_OUT="$opt_out" \
  N4_DOCTOR_BEFORE="$doctor_before" N4_DOCTOR_AFTER="$doctor_after" \
  N4_OK="$OK" N4_NO_VACUUM="$NO_VACUUM" N4_ALLOW_LARGE="$ALLOW_LARGE"

python3 - <<'PY'
import json, os
e = os.environ
def as_int(k):
    try: return int(e.get(k, ""))
    except ValueError: return e.get(k)
def as_json(k):
    try: return json.loads(e.get(k, ""))
    except Exception: return e.get(k, "")
summary = {
    "profile": e["N4_PROFILE"],
    "db": e["N4_DB"],
    "backup": e["N4_BACKUP"],
    "backup_bytes": as_int("N4_BACKUP_BYTES"),
    "backup_sha256": e["N4_BACKUP_SHA"],
    "backup_counts_match_before": e["N4_BACKUP_COUNTS_OK"] == "true",
    "bytes_before": as_int("N4_BYTES_BEFORE"),
    "bytes_after": as_int("N4_BYTES_AFTER"),
    "wal_before": as_int("N4_WAL_BEFORE"),
    "wal_after": as_int("N4_WAL_AFTER"),
    "sessions_before": as_int("N4_SESSIONS_BEFORE"),
    "sessions_after": as_int("N4_SESSIONS_AFTER"),
    "messages_before": as_int("N4_MESSAGES_BEFORE"),
    "messages_after": as_int("N4_MESSAGES_AFTER"),
    "sha256_before": e["N4_SHA_BEFORE"],
    "sha256_after": e["N4_SHA_AFTER"],
    "integrity_check": e["N4_INTEGRITY"],
    "foreign_key_check": e["N4_FK"],
    "optimize_rc": as_int("N4_OPT_RC"),
    "optimize_output": e["N4_OPT_OUT"],
    "doctor_before": as_json("N4_DOCTOR_BEFORE"),
    "doctor_after": as_json("N4_DOCTOR_AFTER"),
    "no_vacuum": e["N4_NO_VACUUM"] == "1",
    "allow_large_profile": e["N4_ALLOW_LARGE"] == "1",
    "ok": e["N4_OK"] == "1",
}
print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
PY

[[ "$OK" -eq 1 ]] && exit 0 || exit 1
