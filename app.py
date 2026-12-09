"""resmon - report the resource usage of the machine it runs on.

Section 2's subject. Like section 1's proclist, the program is deliberately
small: the interesting part is the pipeline around it. But unlike proclist it
has the three properties that make a deployment pipeline necessary at all - it
is a long-running service, it has a dependency, and it has state.

Two details here are real lessons rather than application code:

1. A container does not see the host.
   psutil reads /proc, and inside a container /proc is the container's own
   namespace: its memory limit, its process list. To report the HOST we mount
   the host's /proc read-only at /host/proc and point psutil at it. Without
   this the dashboard shows numbers that look plausible and are wrong, which is
   worse than an error.

2. The database is optional on purpose.
   With DATABASE_URL unset the service still starts, still serves, and reports
   `database: disabled`. A service that refuses to boot without every
   dependency makes deployment all-or-nothing, and makes the staging
   environment expensive. Degrading is a design choice, not laziness.
"""

import os
import socket
import datetime

import psutil
from flask import Flask, jsonify, render_template_string

# psutil reads this module-level path for everything /proc-based, so pointing it
# at the bind-mounted host procfs is all it takes to report the host.
PROCFS_PATH = os.environ.get("PROCFS_PATH")
if PROCFS_PATH:
    psutil.PROCFS_PATH = PROCFS_PATH

# Disk usage is a syscall, not a /proc read, so it needs a path that actually
# belongs to the host filesystem.
HOST_ROOT = os.environ.get("HOST_ROOT", "/")

APP_VERSION = os.environ.get("APP_VERSION", "dev")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "local")
DATABASE_URL = os.environ.get("DATABASE_URL")

app = Flask(__name__)


def host_name():
    """The host's name, not the container's.

    socket.gethostname() inside a container returns the container ID, so the
    dashboard would be titled `527b63dae958` while reporting devops-1's memory.

    The obvious fix does not work, and the reason is worth knowing: reading
    `/host/proc/sys/kernel/hostname` still returns the container's name.
    That file is resolved against the UTS namespace of the process doing the
    reading, not against the procfs mount it was read from. Bind-mounting the
    host's /proc gets you host CPU and memory - which are per-mount - but not
    the host's identity.

    /etc/hostname is an ordinary file, so reading it through the mounted host
    root does work.
    """
    for candidate in (os.environ.get("HOST_HOSTNAME"),):
        if candidate:
            return candidate
    if HOST_ROOT != "/":
        try:
            with open(os.path.join(HOST_ROOT, "etc/hostname")) as fh:
                name = fh.read().strip()
                if name:
                    return name
        except OSError:
            pass
    return socket.gethostname()


# ----------------------------------------------------------------- metrics ---
def read_metrics():
    """One sample of the host's resource usage."""
    # interval=0.1 blocks briefly to produce a real percentage. Without an
    # interval the first call returns 0.0, which looks like an idle machine.
    cpu = psutil.cpu_percent(interval=0.1)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage(HOST_ROOT)

    return {
        "hostname": host_name(),
        "version": APP_VERSION,
        "environment": ENVIRONMENT,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "cpu": {
            "percent": cpu,
            "cores": psutil.cpu_count() or 0,
            "load_1m": round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None,
        },
        "memory": {
            "percent": mem.percent,
            "used_mb": round(mem.used / 1024 / 1024),
            "total_mb": round(mem.total / 1024 / 1024),
        },
        "disk": {
            "percent": disk.percent,
            "used_gb": round(disk.used / 1024 / 1024 / 1024, 1),
            "total_gb": round(disk.total / 1024 / 1024 / 1024, 1),
        },
        "processes": len(psutil.pids()),
    }


# ---------------------------------------------------------------- database ---
def db_connect():
    """Return a connection, or None if there is no database to connect to.

    Deliberately not cached: a pooled connection that died while the database
    container restarted is the classic source of a service that is 'up' and
    broken. Reconnecting per request costs a millisecond on a local socket.
    """
    if not DATABASE_URL:
        return None
    import psycopg

    return psycopg.connect(DATABASE_URL, connect_timeout=3)


_schema_ready = False


def ensure_schema():
    """Make sure the table exists. Raises if the database is unreachable."""
    global _schema_ready
    with db_connect() as conn, conn.cursor() as cur:
        if _schema_ready:
            cur.execute("SELECT 1")
            return
        cur.execute(
            """
                CREATE TABLE IF NOT EXISTS readings (
                    id           BIGSERIAL PRIMARY KEY,
                    recorded_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                    hostname     TEXT        NOT NULL,
                    environment  TEXT        NOT NULL,
                    cpu_percent  REAL        NOT NULL,
                    mem_percent  REAL        NOT NULL,
                    disk_percent REAL        NOT NULL
                )
                """
        )
        conn.commit()
        _schema_ready = True


def db_state():
    """The database's state right now, not at startup.

    This used to be computed once, at import, and stored in app.config. When
    the app won the race against Postgres - which it does whenever the database
    is still running initdb - /healthz reported `error` for the rest of the
    container's life, while writes worked perfectly. A health check that is
    wrong in the reassuring direction is bad; one that is wrong in the alarming
    direction makes every deployment look broken, so people stop reading it.

    Two further reasons not to cache it: gunicorn runs several workers, each
    with its own module state, so the answer would depend on which worker took
    your request; and a database that goes away later would never be noticed.
    """
    if not DATABASE_URL:
        return "disabled"
    try:
        ensure_schema()
        return "connected"
    except Exception as exc:  # noqa: BLE001 - we report, we do not crash
        app.logger.warning("database unavailable: %s", exc)
        return "error"


def db_record(m):
    if not DATABASE_URL:
        return False
    try:
        # Creating the table on first use rather than only at startup means the
        # app recovers on its own from being started before the database, and
        # from a database that was restored empty.
        ensure_schema()
        with db_connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO readings (hostname, environment, cpu_percent,"
                " mem_percent, disk_percent) VALUES (%s, %s, %s, %s, %s)",
                (m["hostname"], m["environment"], m["cpu"]["percent"],
                 m["memory"]["percent"], m["disk"]["percent"]),
            )
            conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("could not record reading: %s", exc)
        return False


def db_history(limit=20):
    if not DATABASE_URL:
        return []
    try:
        with db_connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT recorded_at, cpu_percent, mem_percent, disk_percent"
                " FROM readings ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            return [
                {"recorded_at": r[0].isoformat(), "cpu_percent": r[1],
                 "mem_percent": r[2], "disk_percent": r[3]}
                for r in cur.fetchall()
            ]
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("could not read history: %s", exc)
        return []


# ------------------------------------------------------------------ routes ---
@app.get("/healthz")
def healthz():
    """What the deployment asks before it believes the release worked.

    It reports the database state but does NOT fail on it: the service is
    healthy without one. Deciding what counts as unhealthy is the whole art of
    a health check - make it too strict and a database hiccup rolls back a good
    release; too loose and you promote a broken one.
    """
    return jsonify({
        "status": "ok",
        "version": APP_VERSION,
        "environment": ENVIRONMENT,
        "database": db_state(),
    })


@app.get("/api/metrics")
def api_metrics():
    m = read_metrics()
    m["recorded"] = db_record(m)
    return jsonify(m)


@app.get("/api/history")
def api_history():
    return jsonify({"readings": db_history()})


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>resmon - {{ m.hostname }}</title>
<meta http-equiv="refresh" content="10">
<style>
 body{font:15px/1.5 system-ui,sans-serif;margin:2rem auto;max-width:48rem;color:#1a1a1a}
 h1{font-size:1.3rem;margin-bottom:.2rem}
 .sub{color:#666;font-size:.85rem;margin-bottom:1.5rem}
 .bar{background:#eee;border-radius:3px;height:1.4rem;overflow:hidden;margin:.2rem 0 1rem}
 .fill{height:100%;background:#2d7;transition:width .3s}
 .fill.warn{background:#fb3}.fill.crit{background:#e55}
 .lbl{display:flex;justify-content:space-between;font-size:.9rem}
 table{border-collapse:collapse;width:100%;font-size:.85rem;margin-top:.5rem}
 th,td{text-align:left;padding:.3rem .5rem;border-bottom:1px solid #eee}
 .tag{display:inline-block;padding:.1rem .45rem;border-radius:3px;font-size:.75rem;
      background:#eef;color:#336}
 .off{background:#fee;color:#933}
</style></head><body>
<h1>{{ m.hostname }}</h1>
<div class="sub">
  <span class="tag">{{ m.environment }}</span>
  <span class="tag">v{{ m.version }}</span>
  <span class="tag {{ '' if db == 'connected' else 'off' }}">db: {{ db }}</span>
  &middot; {{ m.processes }} processes &middot; {{ m.cpu.cores }} cores
</div>

{% for name, pct, detail in rows %}
<div class="lbl"><strong>{{ name }}</strong><span>{{ pct }}% &middot; {{ detail }}</span></div>
<div class="bar"><div class="fill {{ 'crit' if pct > 90 else 'warn' if pct > 70 else '' }}"
     style="width:{{ pct }}%"></div></div>
{% endfor %}

{% if history %}
<h2 style="font-size:1rem">Recent readings</h2>
<table><tr><th>when</th><th>cpu</th><th>memory</th><th>disk</th></tr>
{% for r in history %}
<tr><td>{{ r.recorded_at[:19] }}</td><td>{{ r.cpu_percent }}%</td>
    <td>{{ r.mem_percent }}%</td><td>{{ r.disk_percent }}%</td></tr>
{% endfor %}
</table>
{% else %}
<p style="color:#666;font-size:.85rem">History needs a database. Set DATABASE_URL.</p>
{% endif %}
</body></html>"""


@app.get("/")
def index():
    m = read_metrics()
    db_record(m)
    rows = [
        ("CPU", m["cpu"]["percent"], f"load {m['cpu']['load_1m']}"),
        ("Memory", m["memory"]["percent"],
         f"{m['memory']['used_mb']} / {m['memory']['total_mb']} MB"),
        ("Disk", m["disk"]["percent"],
         f"{m['disk']['used_gb']} / {m['disk']['total_gb']} GB"),
    ]
    return render_template_string(
        PAGE, m=m, rows=rows, history=db_history(10), db=db_state())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
