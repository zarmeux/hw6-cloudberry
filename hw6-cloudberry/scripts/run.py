"""Run HW6 on the SSH host, using its configured psql and gpfdist."""
import argparse
import csv
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "load.sql"
GPFDIST_ROOT = Path("/srv/gpfdist")
DEFAULT_CSV = GPFDIST_ROOT / "taxi_small.csv"
TEAM_RE = re.compile(r"team[0-9]{2}")
FIELD_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
MAX_BYTES = 500 * 1024**2
CORE = {
    "pickup_at": ("tpep_pickup_datetime", "lpep_pickup_datetime", "pickup_datetime", "pickup_at", "pickup_ts"),
    "pickup_zone_id": ("pulocationid", "pu_location_id", "pickup_location_id", "pickup_zone_id", "pickup_zone"),
    "trip_distance": ("trip_distance", "distance", "distance_miles", "trip_distance_miles"),
    "total_amount": ("total_amount", "total", "total_usd", "total_amount_usd", "amount_cents"),
}
TYPES = {
    "pickup_at": "timestamp without time zone",
    "pickup_zone_id": "integer",
    "trip_distance": "numeric",
    "total_amount": "numeric",
}
ZONE_COLUMNS = {
    "id": ("locationid", "location_id", "zone_id", "taxi_zone_id"),
    "borough": ("borough",),
    "name": ("zone", "zone_name", "name"),
}


def ident(value):
    return '"' + value.replace('"', '""') + '"'


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def match_columns(names, aliases):
    normalized = {key: {re.sub(r"[^a-z0-9]", "", alias.lower()) for alias in values}
                  for key, values in aliases.items()}
    def norm(name):
        return re.sub(r"[^a-z0-9]", "", name.lower())
    result = {}
    for key, choices in normalized.items():
        matches = [name for name in names if norm(name) in choices]
        if len(matches) != 1:
            raise ValueError(f"{key}: expected one matching column, found {matches}; available: {names}")
        result[key] = matches[0]
    return result


def inspect_csv(path, explicit_columns=None):
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("CSV exceeds the 500 MiB input budget of this script")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream, strict=True)
        fields = explicit_columns.split(",") if explicit_columns else next(rows, [])
        fields = [re.sub(r"[^a-z0-9_]+", "_", field.strip().lower()) for field in fields]
        if not fields or len(set(fields)) != len(fields) or not all(FIELD_RE.fullmatch(f) for f in fields):
            raise ValueError(f"CSV has empty, invalid or duplicate column names: {fields}")
        core = match_columns(fields, CORE)
        zone_idx = fields.index(core["pickup_zone_id"])
        pickup_idx = fields.index(core["pickup_at"])
        count = 0
        for row in rows:
            if len(row) != len(fields):
                raise ValueError(f"CSV line {rows.line_num}: expected {len(fields)} fields, got {len(row)}")
            if not row[pickup_idx].strip():
                raise ValueError(f"CSV line {rows.line_num}: pickup timestamp is missing")
            zone = row[zone_idx].strip()
            if zone and not re.fullmatch(r"[0-9]+(?:\.0+)?", zone):
                raise ValueError(f"CSV line {rows.line_num}: pickup zone must be an integer")
            count += 1
        if not count:
            raise ValueError("CSV contains no data records")
    return fields, core, count


def namespace(team, suffix):
    if not TEAM_RE.fullmatch(team):
        raise ValueError("Expected a team account such as team07")
    if suffix is not None and not re.fullmatch(r"[a-z0-9_]{1,48}", suffix):
        raise ValueError("Suffix must use the lowercase university mailbox name with letters, digits or underscores")
    prefix = team if suffix is None else f"{team}_{suffix}"
    return {key: f"{ident(team)}.{ident(prefix + '_' + key)}" for key in ("ext", "taxi", "daily")}


def render_sql(team, suffix, fields, core, zone, uri, count, has_header, replace):
    names = namespace(team, suffix)
    renamed = {v: k for k, v in core.items()}
    external = ",\n    ".join(f"{ident(field)} text" for field in fields)
    internal = ",\n    ".join(f"{ident(renamed.get(field, field))} {TYPES.get(renamed.get(field, field), 'text')}"
                               for field in fields)
    select = []
    for field in fields:
        canon = renamed.get(field)
        raw = f"e.{ident(field)}"
        if canon:
            raw = f"NULLIF(btrim({raw}), '')"
            cast = "numeric::integer" if canon == "pickup_zone_id" else TYPES[canon]
            raw = f"{raw}::{cast}"
            if canon == "total_amount" and field == "amount_cents":
                raw = f"({raw} / 100)"
        select.append(raw)
    mapping = {
        **{k.upper(): v for k, v in names.items()},
        "TEAM": literal(team),
        "EXT_LITERAL": literal(names["ext"]),
        "URI": literal(uri),
        "CSV_OPTIONS": " (HEADER)" if has_header else "",
        "EXPECTED": str(count),
        "ZONE_ID": ident(zone["id"]),
        "ZONE_BOROUGH": ident(zone["borough"]),
        "ZONE_NAME": ident(zone["name"]),
        "EXT_FIELDS": external,
        "TAXI_FIELDS": internal,
        "SELECT_FIELDS": ",\n    ".join(select),
        "REPLACE": (f"DROP TABLE IF EXISTS {names['daily']};\nDROP TABLE IF EXISTS {names['taxi']};"
                    if replace else "-- Existing internal tables are kept unless --replace was requested."),
    }
    return re.sub(r"@([A-Z_]+)@", lambda m: mapping[m.group(1)], SQL.read_text(encoding="utf-8"))


def probe(command, sql):
    return subprocess.run(command + ["-c", sql], check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout.strip()


def find_connection(team, db_host):
    base = ["psql", "-X", "-w", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-U", team, "-d", "idp"]
    if db_host:
        choices = [base + ["-h", db_host]]
    else:
        choices = [base, base + ["-h", "team-05-nn"]]
    errors = []
    for command in choices:
        try:
            value = probe(command, "SELECT current_user || '/' || current_database()")
            if value != f"{team}/idp":
                raise ValueError(f"Unexpected psql identity: {value}")
            return command
        except subprocess.CalledProcessError as error:
            errors.append(error.stderr.strip())
    raise RuntimeError("psql connection failed:\n" + "\n".join(errors))


def discover_zone(command):
    try:
        result = probe(command, """SELECT attname FROM pg_attribute
            WHERE attrelid = 'public.taxi_zones'::regclass
              AND attnum > 0 AND NOT attisdropped ORDER BY attnum""")
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Cannot inspect public.taxi_zones: {error.stderr.strip()}") from error
    return match_columns(result.splitlines(), ZONE_COLUMNS)


def stream_sql(command, prepared, log):
    with log.open("w", encoding="utf-8") as file, subprocess.Popen(
            command + ["-f", str(prepared)], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace") as process:
        try:
            for line in process.stdout:
                print(line, end="", flush=True)
                file.write(line)
                file.flush()
            if process.wait():
                raise RuntimeError(f"SQL failed (psql status {process.returncode}); see {log}")
        finally:
            if process.poll() is None:
                process.terminate()


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def read_markers(log):
    result = {}
    expected = {"SESSION", "COUNTS", "SEGMENTS", "JOIN", "HOURS", "ZONES", "DAILY", "EXTERNAL", "COMMITTED"}
    output = log.read_text(encoding="utf-8")
    for marker in re.finditer(r"^HW6_([A-Z]+) +", output, re.MULTILINE):
        name = marker[1]
        if name not in expected:
            continue
        if name in result:
            raise RuntimeError(f"Duplicate evidence marker: {name}")
        result[name], _ = json.JSONDecoder().raw_decode(output, marker.end())
    if result.keys() != expected or result["COMMITTED"] is not True or result["EXTERNAL"] is not True:
        raise RuntimeError("SQL evidence is incomplete")
    return result


def markdown_table(rows, fields):
    def cell(value):
        return str(value if value is not None else "NULL").replace("|", "\\|").replace("\n", " ")
    return "\n".join(["| " + " | ".join(fields) + " |", "| " + " | ".join("---" for _ in fields) + " |",
                      *["| " + " | ".join(cell(row[key]) for key in fields) + " |" for row in rows]])


def write_report(run_dir, results, source, checksum, count, names):
    stats = results["COUNTS"]
    segments = results["SEGMENTS"]
    ratio = max(row["rows"] for row in segments) / min(row["rows"] for row in segments)
    join = results["JOIN"]
    daily = results["DAILY"]
    report = f"""# Результат запуска ДЗ №6

Запуск: `{run_dir.name}`. База `{results["SESSION"]["database"]}`, пользователь `{results["SESSION"]["db_user"]}`.

- Источник `{source.name}`, SHA-256 `{checksum}`.
- Строк в CSV — **{count}**, во внешней таблице — **{stats["external_rows"]}**, во внутренней — **{stats["internal_rows"]}**.
- Внутренняя таблица — `{names["taxi"]}`, витрина — `{names["daily"]}`.
- Отношение максимального числа строк на сегменте к минимальному — **{ratio:.4f}**.
- Справочник сопоставил **{join["matched"]}** поездок, без совпадения — **{join["unmatched"]}**.
- Витрина содержит **{len(daily)}** дат. Число поездок и сумма начислений сверены с внутренней таблицей.
- Обе внутренние таблицы прошли `ANALYZE`. Внешняя таблица и временный CSV удалены.

## Распределение

{markdown_table(segments, ["segment", "rows"])}

## Поездки по часу посадки

{markdown_table(results["HOURS"], ["pickup_hour", "trips", "revenue_usd", "avg_distance_mi"])}

## Топ зон посадки по числу поездок

{markdown_table(results["ZONES"], ["borough", "zone", "trips", "revenue_usd"])}

## Дневная витрина

{markdown_table(daily, ["pickup_day", "trips", "revenue_usd", "avg_distance_mi"])}
"""
    (run_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (run_dir / "RESULTS.md").write_text(report, encoding="utf-8")
    # Replace the submission report only after the run and cleanup are complete.
    target = ROOT / "evidence" / "RESULTS.md"
    temporary = run_dir / ".report.tmp"
    temporary.write_text(report, encoding="utf-8")
    temporary.replace(target)


def run(args):
    team = args.team or getpass.getuser()
    names = namespace(team, args.suffix)
    host = args.gpfdist_host or socket.gethostname()
    if not HOST_RE.fullmatch(host) or not 1 <= args.gpfdist_port <= 65535:
        raise ValueError("Invalid gpfdist hostname or port")
    if args.expected_rows <= 0:
        raise ValueError("--expected-rows must be positive")
    source = args.csv.resolve()
    folder = GPFDIST_ROOT / team
    if not folder.is_dir():
        raise ValueError(f"Team directory does not exist: {folder}")
    os.environ.setdefault("PGCONNECT_TIMEOUT", "8")
    conn = find_connection(team, args.db_host)
    zone = discover_zone(conn)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}"
    run_dir = ROOT / "evidence" / "runs" / run_id
    run_dir.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="hw6-sql-") as work:
        fd, path = tempfile.mkstemp(prefix=f"{team}_hw6_", suffix=".csv", dir=folder)
        staged = Path(path)
        os.close(fd)
        try:
            if source.stat().st_size > MAX_BYTES:
                raise ValueError("CSV exceeds the 500 MiB input budget of this script")
            shutil.copyfile(source, staged)
            fields, core, count = inspect_csv(staged, args.columns)
            if count != args.expected_rows:
                raise ValueError(f"CSV contains {count} records, expected {args.expected_rows}")
            checksum = digest(staged)
            staged.chmod(0o644)
            uri = f"gpfdist://{host}:{args.gpfdist_port}/{team}/{staged.name}"
            print(f"CSV: {count} rows; columns={fields}; sha256={checksum}\nExternal URI: {uri}", flush=True)
            generated = Path(work) / "load.sql"
            rendered = render_sql(team, args.suffix, fields, core, zone, uri, count, args.columns is None, args.replace)
            generated.write_text(rendered, encoding="utf-8")
            (run_dir / "executed.sql").write_text(rendered, encoding="utf-8")
            stream_sql(conn, generated, run_dir / "psql.log")
            results = read_markers(run_dir / "psql.log")
            if results["COUNTS"] != {"external_rows": count, "internal_rows": count}:
                raise RuntimeError("SQL counts do not match the staged CSV")
        finally:
            staged.unlink(missing_ok=True)
    if os.path.lexists(staged):
        raise RuntimeError(f"Temporary file still exists: {staged}")
    (run_dir / "cleanup.txt").write_text(
        f"External table absent after COMMIT; temporary file removed: {staged}\n", encoding="utf-8")
    write_report(run_dir, results, source, checksum, count, names)
    print(f"HW6_OK {run_dir}")


def interrupt(*_):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team", help="teamNN; defaults to the current SSH username")
    parser.add_argument("--suffix", help="university mailbox name without domain for individual submissions")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--expected-rows", type=int, default=100_000)
    parser.add_argument("--columns", help="ordered comma-separated column names for a headerless CSV")
    parser.add_argument("--gpfdist-host", help="hostname reachable from both database segments (default: SSH host name)")
    parser.add_argument("--gpfdist-port", type=int, default=8081)
    parser.add_argument("--db-host", help="explicit psql host; by default try configured connection then team-05-nn")
    parser.add_argument("--replace", action="store_true", help="replace this prefix's internal tables in one transaction")
    try:
        run(parser.parse_args())
    except (ValueError, RuntimeError, OSError, csv.Error, KeyboardInterrupt) as error:
        print(f"HW6_FAILED: {error or 'interrupted'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
