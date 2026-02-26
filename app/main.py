from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from dotenv import load_dotenv

import os, json, math, statistics
from datetime import datetime, timezone
import psycopg2
from psycopg2.extras import RealDictCursor, execute_values

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")

app = FastAPI(title="BESS Demo")
app.mount("/static", StaticFiles(directory="ui/static"), name="static")
templates = Jinja2Templates(directory="ui/templates")

# cache
CELL_ORDER_CACHE: dict[int, list[int]] = {}
TEMP_STRIDE_CACHE: dict[int, int] = {}

# ---------------- DB helpers ----------------
def get_conn():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL missing. Check .env")
    return psycopg2.connect(DATABASE_URL)

def query_all(sql: str, params=()):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return cur.fetchall()

def query_one(sql: str, params=()):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return cur.fetchone()

def exec_sql(sql: str, params=()):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)

def get_cell_order(container_id: int) -> list[int]:
    if container_id in CELL_ORDER_CACHE:
        return CELL_ORDER_CACHE[container_id]

    rows = query_all(
        """
        select c.id
        from cell c
        join module m on m.id = c.module_id
        join rack r on r.id = m.rack_id
        where r.container_id = %s
        order by r.rack_no asc, m.module_no asc, c.cell_no asc
        """,
        (container_id,),
    )
    ids = [r["id"] for r in rows]
    CELL_ORDER_CACHE[container_id] = ids
    return ids

def get_temp_stride(container_id: int) -> int:
    if container_id in TEMP_STRIDE_CACHE:
        return TEMP_STRIDE_CACHE[container_id]

    row = query_one(
        """
        select sc.temp_stride
        from structure_config sc
        join container c on c.name = sc.container_name
        where c.id = %s
        order by sc.created_at desc
        limit 1
        """,
        (container_id,),
    )

    stride = int(row["temp_stride"]) if row else 1
    if stride < 1:
        stride = 1

    TEMP_STRIDE_CACHE[container_id] = stride
    return stride
# ---------------- Health ----------------
@app.get("/health")
def health():
    return {"status": "ok"}

# ---------------- Admin reset ----------------
@app.post("/api/admin/reset")
def reset_all():
    global CELL_ORDER_CACHE, TEMP_STRIDE_CACHE
    CELL_ORDER_CACHE = {}
    TEMP_STRIDE_CACHE = {}

    exec_sql(
        """
        truncate table
          asset_snapshot_10s,
          network_snapshot_10s,
          inverter_snapshot_10s,
          rack_snapshot_10s,
          container_snapshot_10s,
          cell_measurement,
          agg_container_1m,
          event,
          asset,
          network,
          inverter,
          cell,
          module,
          rack,
          container,
          site,
          structure_config
        restart identity cascade
        """
    )
    return {"ok": True}

# ---------------- Topology: structure definition ----------------
class StructureReq(BaseModel):
    site_name: str = "DemoSite"
    container_name: str = "Container-01"
    racks: int = 10
    modules_per_rack: int = 10
    cells_per_module: int = 20
    temp_stride: int = Field(1, description="1 = temp for each cell, 2 = 1 temp per 2 cells, 3 = 1 temp per 3 cells")

@app.post("/api/topology/create_structure")
def create_structure(req: StructureReq):
    """
    Creates structure from definition:
    racks x modules_per_rack x cells_per_module
    also creates inverter/network/assets (PV/WIND/CONSUMER)
    Stores temp_stride in structure_config.
    """
    global CELL_ORDER_CACHE, TEMP_STRIDE_CACHE
    CELL_ORDER_CACHE = {}
    TEMP_STRIDE_CACHE = {}

    if req.racks <= 0 or req.modules_per_rack <= 0 or req.cells_per_module <= 0:
        return {"error": "Invalid racks/modules/cells values"}
    if req.temp_stride not in (1, 2, 3):
        return {"error": "temp_stride must be 1/2/3"}

    expected_cells = req.racks * req.modules_per_rack * req.cells_per_module

    with get_conn() as conn:
        with conn.cursor() as cur:
            # store config
            cur.execute(
                """
                insert into structure_config(site_name, container_name, racks, modules_per_rack, cells_per_module, temp_stride)
                values (%s,%s,%s,%s,%s,%s)
                """,
                (req.site_name, req.container_name, req.racks, req.modules_per_rack, req.cells_per_module, req.temp_stride),
            )

            # site
            cur.execute(
                """
                insert into site(name) values (%s)
                on conflict (name) do update set name=excluded.name
                returning id
                """,
                (req.site_name,),
            )
            site_id = cur.fetchone()[0]

            # container
            cur.execute(
                """
                insert into container(site_id, name) values (%s, %s)
                on conflict (site_id, name) do update set name=excluded.name
                returning id
                """,
                (site_id, req.container_name),
            )
            container_id = cur.fetchone()[0]

            # check current cells count
            cur.execute(
                """
                select count(*) from cell c
                join module m on m.id=c.module_id
                join rack r on r.id=m.rack_id
                where r.container_id=%s
                """,
                (container_id,),
            )
            existing_cells = cur.fetchone()[0]
            if existing_cells not in (0, expected_cells):
                return {"error": f"Container exists with {existing_cells} cells. Call /api/admin/reset then retry."}

            if existing_cells == 0:
                # racks
                rack_rows = [(container_id, rno) for rno in range(1, req.racks + 1)]
                execute_values(
                    cur,
                    "insert into rack(container_id, rack_no) values %s on conflict (container_id, rack_no) do nothing",
                    rack_rows,
                )
                cur.execute("select id, rack_no from rack where container_id=%s order by rack_no", (container_id,))
                rack_map = {rack_no: rid for (rid, rack_no) in cur.fetchall()}

                # modules
                mod_rows = []
                for rno in range(1, req.racks + 1):
                    rid = rack_map[rno]
                    for mno in range(1, req.modules_per_rack + 1):
                        mod_rows.append((rid, mno))
                execute_values(
                    cur,
                    "insert into module(rack_id, module_no) values %s on conflict (rack_id, module_no) do nothing",
                    mod_rows,
                    page_size=2000,
                )

                # module map
                cur.execute(
                    """
                    select m.id, r.rack_no, m.module_no
                    from module m
                    join rack r on r.id=m.rack_id
                    where r.container_id=%s
                    """,
                    (container_id,),
                )
                module_map = {(rno, mno): mid for (mid, rno, mno) in cur.fetchall()}

                # cells
                cell_rows = []
                for rno in range(1, req.racks + 1):
                    for mno in range(1, req.modules_per_rack + 1):
                        mid = module_map[(rno, mno)]
                        for cno in range(1, req.cells_per_module + 1):
                            code = f"R{rno:02d}-M{mno:02d}-C{cno:02d}"
                            cell_rows.append((mid, cno, code))
                execute_values(
                    cur,
                    "insert into cell(module_id, cell_no, cell_code) values %s on conflict (cell_code) do nothing",
                    cell_rows,
                    page_size=5000,
                )

            # inverter + network + assets (idempotent)
            cur.execute(
                "insert into inverter(container_id, name) values (%s,%s) on conflict(container_id, name) do update set name=excluded.name returning id",
                (container_id, "PCS-01"),
            )
            inverter_id = cur.fetchone()[0]

            cur.execute(
                "insert into network(container_id, name) values (%s,%s) on conflict(container_id, name) do update set name=excluded.name returning id",
                (container_id, "GRID-01"),
            )
            network_id = cur.fetchone()[0]

            # assets (PV/WIND/CONSUMER)
            assets = [("PV", "PV-01"), ("WIND", "WIND-01"), ("CONSUMER", "LOAD-01")]
            asset_ids = []
            for kind, name in assets:
                cur.execute(
                    """
                    insert into asset(container_id, kind, name) values (%s,%s,%s)
                    on conflict(container_id, kind, name) do update set name=excluded.name
                    returning id
                    """,
                    (container_id, kind, name),
                )
                asset_ids.append(cur.fetchone()[0])

    # cache stride
    TEMP_STRIDE_CACHE[container_id] = req.temp_stride

    return {
        "site_id": site_id,
        "container_id": container_id,
        "cells": expected_cells,
        "temp_stride": req.temp_stride,
        "inverter_id": inverter_id,
        "network_id": network_id,
        "status": "created_or_ok",
    }

# Backward compatible: default topology
@app.post("/api/topology/create_default")
def create_default():
    return create_structure(StructureReq())

# ---------------- Telemetry: Cells ----------------
class BulkCellTelemetry(BaseModel):
    container_id: int
    ts: datetime | None = None
    voltages: list[float]
    temperatures: list[float]  # can be full (cells) OR shorter (cells/temp_stride)
    soc: list[float] | None = None

def expand_temperatures(temps: list[float], total_cells: int, stride: int) -> list[float]:
    """
    If customer provides 1 temperature per N cells, expand it to per-cell list.
    Example: stride=2 and total_cells=10 => temps length can be 5 -> expanded to 10.
    """
    if stride <= 1:
        return temps
    expected = math.ceil(total_cells / stride)
    if len(temps) == total_cells:
        return temps
    if len(temps) != expected:
        raise ValueError(f"temperatures length should be {total_cells} or {expected} for stride={stride}")
    expanded = []
    for t in temps:
        expanded.extend([t] * stride)
    return expanded[:total_cells]

@app.post("/api/telemetry/cells/bulk")
def ingest_cells(payload: BulkCellTelemetry):
    ts = payload.ts or datetime.now(timezone.utc)

    n = len(payload.voltages)
    if n == 0:
        return {"error": "empty voltages"}

    cell_ids = get_cell_order(payload.container_id)
    if len(cell_ids) != n:
        return {"error": f"Expected {len(cell_ids)} voltages for container_id={payload.container_id}, got {n}"}

    stride = TEMP_STRIDE_CACHE.get(payload.container_id) or get_temp_stride(payload.container_id)
    try:
        temps = expand_temperatures(payload.temperatures, n, stride)
    except Exception as e:
        return {"error": str(e)}

    if payload.soc is not None and len(payload.soc) != n:
        return {"error": "soc length mismatch"}

    rows = []
    for i in range(n):
        soc = payload.soc[i] if payload.soc is not None else None
        rows.append((ts, cell_ids[i], float(payload.voltages[i]), float(temps[i]), soc))

    with get_conn() as conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                "insert into cell_measurement(ts, cell_id, voltage, temperature, soc) values %s",
                rows,
                page_size=5000,
            )

    # container KPIs
    avg_temp = sum(temps) / n
    max_temp = max(temps)
    min_temp = min(temps)
    min_v = min(payload.voltages)
    max_v = max(payload.voltages)
    delta_temp = max_temp - min_temp
    delta_v = max_v - min_v

    # snapshot 10s (for chart)
    exec_sql(
        """
        insert into container_snapshot_10s(ts, container_id, avg_temp, max_temp, min_v, max_v, delta_temp, delta_v)
        values (%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (ts, payload.container_id, avg_temp, max_temp, min_v, max_v, delta_temp, delta_v),
    )

    # 1-minute aggregate
    ts_minute = ts.replace(second=0, microsecond=0)
    std_v = float(statistics.pstdev(payload.voltages)) if n > 1 else 0.0
    exec_sql(
        """
        insert into agg_container_1m(ts_minute, container_id, avg_temp, max_temp, min_v, max_v, std_v, delta_temp, delta_v)
        values (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        on conflict (ts_minute, container_id) do update set
          avg_temp=excluded.avg_temp,
          max_temp=excluded.max_temp,
          min_v=excluded.min_v,
          max_v=excluded.max_v,
          std_v=excluded.std_v,
          delta_temp=excluded.delta_temp,
          delta_v=excluded.delta_v
        """,
        (ts_minute, payload.container_id, avg_temp, max_temp, min_v, max_v, std_v, delta_temp, delta_v),
    )

    # Simple events (limits + spreads)
    events = []
    if max_temp > 45:
        events.append((ts, "HIGH", "container", payload.container_id, "TEMP_HIGH", f"Max temperature {max_temp:.2f}°C", json.dumps({"max_temp": max_temp})))
    if min_v < 3.0:
        events.append((ts, "HIGH", "container", payload.container_id, "VOLT_LOW", f"Min voltage {min_v:.3f}V", json.dumps({"min_v": min_v})))
    if delta_temp > 10:
        events.append((ts, "MED", "container", payload.container_id, "DELTA_TEMP", f"Temperature spread ΔT {delta_temp:.2f}°C", json.dumps({"delta_temp": delta_temp})))
    if delta_v > 0.25:
        events.append((ts, "MED", "container", payload.container_id, "DELTA_VOLT", f"Voltage spread ΔV {delta_v:.3f}V", json.dumps({"delta_v": delta_v})))

    # Nelson-like rules (demo, container avg_temp)
    nelson_events = run_nelson_rules(payload.container_id)
    events.extend(nelson_events)

    if events:
        with get_conn() as conn:
            with conn.cursor() as cur:
                execute_values(
                    cur,
                    "insert into event(ts, severity, scope_type, scope_id, rule, message, payload) values %s",
                    events,
                    page_size=500,
                )

    return {"ok": True, "inserted": n, "temp_stride": stride, "ts": ts.isoformat()}

# ---------------- Telemetry: Racks ----------------
class RackBulk(BaseModel):
    container_id: int
    ts: datetime | None = None
    avg_temp: list[float]
    min_v: list[float]
    max_v: list[float]
    soc: list[float]
    soh: list[float]
    current_ac: list[float]

@app.post("/api/telemetry/racks/bulk")
def ingest_racks(payload: RackBulk):
    ts = payload.ts or datetime.now(timezone.utc)

    racks = query_all("select id, rack_no from rack where container_id=%s order by rack_no", (payload.container_id,))
    rack_ids = [r["id"] for r in racks]
    n = len(rack_ids)

    arrays = [payload.avg_temp, payload.min_v, payload.max_v, payload.soc, payload.soh, payload.current_ac]
    if any(len(a) != n for a in arrays):
        return {"error": f"Rack arrays must match rack count={n}"}

    rows = []
    for i in range(n):
        rows.append((ts, rack_ids[i], float(payload.avg_temp[i]), float(payload.min_v[i]), float(payload.max_v[i]),
                     float(payload.soc[i]), float(payload.soh[i]), float(payload.current_ac[i])))

    with get_conn() as conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                """
                insert into rack_snapshot_10s(ts, rack_id, avg_temp, min_v, max_v, soc, soh, current_ac)
                values %s
                """,
                rows,
                page_size=2000,
            )

    return {"ok": True, "racks": n}

# ---------------- Telemetry: Inverter ----------------
class InverterSnap(BaseModel):
    inverter_id: int
    ts: datetime | None = None
    dc_bus_v: float
    dc_current: float
    ac_voltage: float
    ac_current: float
    frequency: float
    temp: float

@app.post("/api/telemetry/inverter")
def ingest_inverter(p: InverterSnap):
    ts = p.ts or datetime.now(timezone.utc)
    exec_sql(
        """
        insert into inverter_snapshot_10s(ts, inverter_id, dc_bus_v, dc_current, ac_voltage, ac_current, frequency, temp)
        values (%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (ts, p.inverter_id, p.dc_bus_v, p.dc_current, p.ac_voltage, p.ac_current, p.frequency, p.temp),
    )
    return {"ok": True}

# ---------------- Telemetry: Network ----------------
class NetworkSnap(BaseModel):
    network_id: int
    ts: datetime | None = None
    grid_voltage: float
    frequency: float

@app.post("/api/telemetry/network")
def ingest_network(p: NetworkSnap):
    ts = p.ts or datetime.now(timezone.utc)
    exec_sql(
        """
        insert into network_snapshot_10s(ts, network_id, grid_voltage, frequency)
        values (%s,%s,%s,%s)
        """,
        (ts, p.network_id, p.grid_voltage, p.frequency),
    )
    return {"ok": True}

# ---------------- Telemetry: Assets (PV/WIND/CONSUMER) ----------------
class AssetItem(BaseModel):
    asset_id: int
    p_kw: float

class AssetBulk(BaseModel):
    ts: datetime | None = None
    items: list[AssetItem]

@app.post("/api/telemetry/assets/bulk")
def ingest_assets(p: AssetBulk):
    ts = p.ts or datetime.now(timezone.utc)
    rows = [(ts, it.asset_id, float(it.p_kw)) for it in p.items]
    with get_conn() as conn:
        with conn.cursor() as cur:
            execute_values(cur, "insert into asset_snapshot_10s(ts, asset_id, p_kw) values %s", rows, page_size=2000)
    return {"ok": True, "count": len(rows)}

# ---------------- Nelson rules (demo) ----------------
def run_nelson_rules(container_id: int):
    """
    Minimal Nelson-like rules on container avg_temp (snapshot 10s):
    R1: latest point beyond 3 sigma of last 30
    R2: 9 points in a row on same side of mean
    R3: 6 points trending up or down
    """
    rows = query_all(
        """
        select ts, avg_temp
        from container_snapshot_10s
        where container_id=%s
        order by ts desc
        limit 60
        """,
        (container_id,),
    )
    if len(rows) < 15:
        return []

    rows = list(reversed(rows))
    series = [float(r["avg_temp"]) for r in rows]
    latest = series[-1]

    base = series[-31:-1] if len(series) >= 31 else series[:-1]
    if len(base) < 10:
        return []

    mean = statistics.mean(base)
    sd = statistics.pstdev(base) if len(base) > 1 else 0.0
    if sd == 0:
        return []

    events = []

    # R1
    if latest > mean + 3 * sd or latest < mean - 3 * sd:
        events.append((rows[-1]["ts"], "MED", "container", container_id, "NELSON_R1",
                       f"Nelson R1: avg temp {latest:.2f} beyond 3σ (mean {mean:.2f}, σ {sd:.2f})",
                       json.dumps({"latest": latest, "mean": mean, "sd": sd})))

    # R2: 9 points same side
    last9 = series[-9:]
    if len(last9) == 9:
        above = all(x > mean for x in last9)
        below = all(x < mean for x in last9)
        if above or below:
            side = "above" if above else "below"
            events.append((rows[-1]["ts"], "LOW", "container", container_id, "NELSON_R2",
                           f"Nelson R2: 9 points in a row {side} mean ({mean:.2f})",
                           json.dumps({"mean": mean, "side": side})))

    # R3: 6 point trend up or down
    last6 = series[-6:]
    if len(last6) == 6:
        up = all(last6[i] < last6[i+1] for i in range(5))
        down = all(last6[i] > last6[i+1] for i in range(5))
        if up or down:
            dirn = "up" if up else "down"
            events.append((rows[-1]["ts"], "LOW", "container", container_id, "NELSON_R3",
                           f"Nelson R3: 6-point trend {dirn}",
                           json.dumps({"trend": dirn})))

    return events

# ---------------- Dashboard chart API ----------------
@app.get("/api/dashboard/chart")
def api_dashboard_chart(container_id: int = 1):
    rows = query_all(
        """
        select ts, avg_temp
        from container_snapshot_10s
        where container_id=%s
        order by ts desc
        limit 360
        """,
        (container_id,),
    )
    rows = list(reversed(rows))
    return {
        "labels": [r["ts"].strftime("%H:%M:%S") for r in rows],
        "avg_temp": [float(r["avg_temp"]) for r in rows],
    }

# ---------------- UI: Dashboard ----------------
@app.get("/ui/dashboard", response_class=HTMLResponse)
def ui_dashboard(request: Request, container_id: int = 1):
    latest = query_one(
        "select * from agg_container_1m where container_id=%s order by ts_minute desc limit 1",
        (container_id,),
    ) or {"max_temp": 0, "min_v": 0, "delta_temp": 0, "delta_v": 0}

    events_1h = query_one("select count(*) as c from event where ts > now() - interval '1 hour'")["c"]

    # hottest / low voltage (latest per cell)
    hottest = query_all(
        """
        with latest as (
          select distinct on (cm.cell_id)
            cm.cell_id, cm.ts, cm.voltage, cm.temperature
          from cell_measurement cm
          join cell c on c.id=cm.cell_id
          join module m on m.id=c.module_id
          join rack r on r.id=m.rack_id
          where r.container_id=%s
          order by cm.cell_id, cm.ts desc
        )
        select l.ts, l.voltage, l.temperature, c.cell_code
        from latest l join cell c on c.id=l.cell_id
        order by l.temperature desc
        limit 10
        """,
        (container_id,),
    )

    lowv = query_all(
        """
        with latest as (
          select distinct on (cm.cell_id)
            cm.cell_id, cm.ts, cm.voltage, cm.temperature
          from cell_measurement cm
          join cell c on c.id=cm.cell_id
          join module m on m.id=c.module_id
          join rack r on r.id=m.rack_id
          where r.container_id=%s
          order by cm.cell_id, cm.ts desc
        )
        select l.ts, l.voltage, l.temperature, c.cell_code
        from latest l join cell c on c.id=l.cell_id
        order by l.voltage asc
        limit 10
        """,
        (container_id,),
    )

    rows = query_all(
        """
        select ts, avg_temp
        from container_snapshot_10s
        where container_id=%s
        order by ts desc
        limit 180
        """,
        (container_id,),
    )
    rows = list(reversed(rows))
    chart = {
        "labels": [r["ts"].strftime("%H:%M:%S") for r in rows],
        "avg_temp": [float(r["avg_temp"]) for r in rows],
    }

    kpi = {
        "max_temp": f"{float(latest['max_temp']):.2f}",
        "min_v": f"{float(latest['min_v']):.3f}",
        "delta_temp": f"{float(latest['delta_temp']):.2f}",
        "delta_v": f"{float(latest['delta_v']):.3f}",
        "events_1h": events_1h,
    }

    return templates.TemplateResponse(
        "dashboard.html",
        {"request": request, "title": "AiTrace BESS Dashboard", "kpi": kpi, "hottest": hottest, "lowv": lowv, "chart": chart},
    )

# Partial for dashboard (returns ONLY inner HTML of live tables)
@app.get("/ui/partials/dashboard_data", response_class=HTMLResponse)
def ui_dashboard_partial(container_id: int = 1):
    hottest = query_all(
        """
        with latest as (
          select distinct on (cm.cell_id)
            cm.cell_id, cm.ts, cm.voltage, cm.temperature
          from cell_measurement cm
          join cell c on c.id=cm.cell_id
          join module m on m.id=c.module_id
          join rack r on r.id=m.rack_id
          where r.container_id=%s
          order by cm.cell_id, cm.ts desc
        )
        select l.ts, l.voltage, l.temperature, c.cell_code
        from latest l join cell c on c.id=l.cell_id
        order by l.temperature desc
        limit 10
        """,
        (container_id,),
    )

    lowv = query_all(
        """
        with latest as (
          select distinct on (cm.cell_id)
            cm.cell_id, cm.ts, cm.voltage, cm.temperature
          from cell_measurement cm
          join cell c on c.id=cm.cell_id
          join module m on m.id=c.module_id
          join rack r on r.id=m.rack_id
          where r.container_id=%s
          order by cm.cell_id, cm.ts desc
        )
        select l.ts, l.voltage, l.temperature, c.cell_code
        from latest l join cell c on c.id=l.cell_id
        order by l.voltage asc
        limit 10
        """,
        (container_id,),
    )

    html = f"""
    <div class="card-title">Cell Extremes (Top 10)</div>
    <div style="display:grid; grid-template-columns:1fr 1fr; gap:12px;">
      <div>
        <div class="card-title" style="margin-top:0;">Hottest Cells</div>
        <table class="tbl">
          <tr><th>Cell</th><th>Temp</th><th>Voltage</th><th>Time</th></tr>
          {''.join([f"<tr><td><a href='/ui/cell/{r['cell_code']}'>{r['cell_code']}</a></td><td>{float(r['temperature']):.2f}</td><td>{float(r['voltage']):.3f}</td><td class='muted'>{r['ts']}</td></tr>" for r in hottest])}
        </table>
      </div>
      <div>
        <div class="card-title" style="margin-top:0;">Lowest Voltage Cells</div>
        <table class="tbl">
          <tr><th>Cell</th><th>Voltage</th><th>Temp</th><th>Time</th></tr>
          {''.join([f"<tr><td><a href='/ui/cell/{r['cell_code']}'>{r['cell_code']}</a></td><td>{float(r['voltage']):.3f}</td><td>{float(r['temperature']):.2f}</td><td class='muted'>{r['ts']}</td></tr>" for r in lowv])}
        </table>
      </div>
    </div>
    """
    return html

# ---------------- UI: Cell detail ----------------
@app.get("/ui/cell/{cell_code}", response_class=HTMLResponse)
def ui_cell_detail(request: Request, cell_code: str):
    row = query_one("select id, cell_code from cell where cell_code=%s", (cell_code,))
    if not row:
        return templates.TemplateResponse("events.html", {"request": request, "title": "Cell", "rows": []})

    cell_id = row["id"]
    points = query_all(
        """
        select ts, voltage, temperature
        from cell_measurement
        where cell_id=%s
        order by ts desc
        limit 360
        """,
        (cell_id,),
    )
    points = list(reversed(points))

    labels = [p["ts"].strftime("%H:%M:%S") for p in points]
    v = [float(p["voltage"]) for p in points]
    t = [float(p["temperature"]) for p in points]

    return templates.TemplateResponse(
        "cell_detail.html",
        {"request": request, "title": f"Cell {cell_code}", "cell_code": cell_code, "labels": labels, "voltages": v, "temps": t},
    )

# ---------------- UI: Systems page (NEW) ----------------
@app.get("/ui/systems", response_class=HTMLResponse)
def ui_systems(request: Request, container_id: int = 1, temp_gt: float | None = None, volt_lt: float | None = None):
    # Container snapshot
    cont = query_one(
        "select * from container_snapshot_10s where container_id=%s order by ts desc limit 1",
        (container_id,),
    ) or {"avg_temp": 0, "max_temp": 0, "min_v": 0, "max_v": 0, "delta_temp": 0, "delta_v": 0}

    # Inverter + Network latest
    inv = query_one(
        """
        select i.name, s.*
        from inverter i
        join inverter_snapshot_10s s on s.inverter_id=i.id
        where i.container_id=%s
        order by s.ts desc
        limit 1
        """,
        (container_id,),
    )
    net = query_one(
        """
        select n.name, s.*
        from network n
        join network_snapshot_10s s on s.network_id=n.id
        where n.container_id=%s
        order by s.ts desc
        limit 1
        """,
        (container_id,),
    )

    # Assets latest (PV/WIND/CONSUMER)
    assets = query_all(
        """
        with last as (
          select distinct on (a.id)
            a.kind, a.name, s.ts, s.p_kw
          from asset a
          left join asset_snapshot_10s s on s.asset_id=a.id
          where a.container_id=%s
          order by a.id, s.ts desc nulls last
        )
        select * from last
        order by kind, name
        """,
        (container_id,),
    )

    # Rack table latest
    racks = query_all(
        """
        with last as (
          select distinct on (r.id)
            r.rack_no, s.ts, s.avg_temp, s.min_v, s.max_v, s.soc, s.soh, s.current_ac
          from rack r
          left join rack_snapshot_10s s on s.rack_id=r.id
          where r.container_id=%s
          order by r.id, s.ts desc nulls last
        )
        select * from last order by rack_no
        """,
        (container_id,),
    )

    # Filter cells (threshold)
    filtered = []
    if temp_gt is not None or volt_lt is not None:
        cond = []
        params = [container_id]
        if temp_gt is not None:
            cond.append("l.temperature > %s")
            params.append(float(temp_gt))
        if volt_lt is not None:
            cond.append("l.voltage < %s")
            params.append(float(volt_lt))
        where = " and ".join(cond) if cond else "1=1"

        filtered = query_all(
            f"""
            with latest as (
              select distinct on (cm.cell_id)
                cm.cell_id, cm.ts, cm.voltage, cm.temperature
              from cell_measurement cm
              join cell c on c.id=cm.cell_id
              join module m on m.id=c.module_id
              join rack r on r.id=m.rack_id
              where r.container_id=%s
              order by cm.cell_id, cm.ts desc
            )
            select l.ts, l.voltage, l.temperature, c.cell_code
            from latest l join cell c on c.id=l.cell_id
            where {where}
            order by l.temperature desc
            limit 50
            """,
            tuple(params),
        )

    return templates.TemplateResponse(
        "systems.html",
        {
            "request": request,
            "title": "Systems",
            "container": cont,
            "inverter": inv,
            "network": net,
            "assets": assets,
            "racks": racks,
            "filtered": filtered,
            "temp_gt": temp_gt,
            "volt_lt": volt_lt,
        },
    )

# ---------------- UI: Rules page (NEW) ----------------
@app.get("/ui/rules", response_class=HTMLResponse)
def ui_rules(request: Request, container_id: int = 1):
    rows = query_all(
        """
        select ts, severity, rule, message
        from event
        where rule like %s
        order by ts desc
        limit 200
        """,
        ("NELSON_%",),
    )
    return templates.TemplateResponse(
        "rules.html",
        {"request": request, "title": "Rules", "rows": rows},
    )

# ---------------- UI: Events page (clean template) ----------------
@app.get("/ui/events", response_class=HTMLResponse)
def ui_events(request: Request):
    rows = query_all(
        "select ts, severity, scope_type, rule, message from event order by ts desc limit 500"
    )
    return templates.TemplateResponse(
        "events.html",
        {"request": request, "title": "Events", "rows": rows},
    )


@app.get("/ui/heatmap", response_class=HTMLResponse)
def ui_heatmap(request: Request):
    # default open container->temp
    return templates.TemplateResponse(
        "heatmap.html",
        {"request": request, "title": "Heatmap"},
    )
def _norm(value: float, vmin: float, vmax: float) -> float:
    if vmax <= vmin:
        return 0.5
    x = (value - vmin) / (vmax - vmin)
    return max(0.0, min(1.0, x))

@app.get("/ui/partials/heatmap", response_class=HTMLResponse)
def ui_heatmap_partial(
    request: Request,
    level: str = "container",
    metric: str = "temp",     # "temp" or "volt"
    container_id: int = 1,
    rack_no: int | None = None,
    module_no: int | None = None
):
    def _norm(value: float, vmin: float, vmax: float) -> float:
        if vmax <= vmin:
            return 0.5
        x = (value - vmin) / (vmax - vmin)
        return max(0.0, min(1.0, x))
    def metric_names(metric: str):
        if metric == "temp":
            return "Temperature (°C)", "linear-gradient(90deg, hsl(120,75%,38%), hsl(55,90%,45%), hsl(0,85%,52%))"
        else:
            # voltage: low bad -> red, high good -> green
            return "Voltage (V)", "linear-gradient(90deg, hsl(0,85%,52%), hsl(55,90%,45%), hsl(120,75%,38%))"

    def badge_for(metric: str, val: float):
        if metric == "temp":
            if val > 45: return ("CRIT", "badge-crit")
            if val >= 40: return ("WARN", "badge-warn")
            return ("OK", "badge-ok")
        else:
            # voltage
            if val < 3.0: return ("CRIT", "badge-crit")
            if val < 3.10: return ("WARN", "badge-warn")
            return ("OK", "badge-ok")

    def tile_color(metric: str, n: float) -> str:
        # green<->red mapping
        if metric == "temp":
            hue = 120 * (1 - n)      # low temp -> green, high temp -> red
        else:
            hue = 120 * n            # low volt -> red, high volt -> green
        return f"background: hsla({hue:.0f}, 80%, 45%, 0.28);"
    # 1) CONTAINER -> rack tiles
    if level == "container":
        rows = query_all(
            """
            with latest as (
              select distinct on (cm.cell_id)
                cm.cell_id, cm.voltage, cm.temperature
              from cell_measurement cm
              join cell c on c.id=cm.cell_id
              join module m on m.id=c.module_id
              join rack r on r.id=m.rack_id
              where r.container_id=%s
              order by cm.cell_id, cm.ts desc
            )
            select r.rack_no,
                   max(l.temperature) as max_temp,
                   min(l.voltage)     as min_v
            from latest l
            join cell c on c.id=l.cell_id
            join module m on m.id=c.module_id
            join rack r on r.id=m.rack_id
            where r.container_id=%s
            group by r.rack_no
            order by r.rack_no
            """,
            (container_id, container_id),
        )

        values = [float(r["max_temp"]) if metric == "temp" else float(r["min_v"]) for r in rows] or [0, 1]
        vmin, vmax = min(values), max(values)

        tiles = []
        for r in rows:
            val = float(r["max_temp"]) if metric == "temp" else float(r["min_v"])
            n = _norm(val, vmin, vmax)
            alpha = 0.12 + 0.68 * n
            badge_text, badge_class = badge_for(metric, val)
            tiles.append({
                "title": f"Rack R{int(r['rack_no']):02d}",
                "sub": "Click to open rack",
                "value": f"{val:.2f}" if metric == "temp" else f"{val:.3f}",
                "style": f"background: rgba(76,201,240,{alpha:.3f});",
                "style": tile_color(metric, n),
                "badge_text": badge_text,
                "badge_class": badge_class,
                "link": f"/ui/heatmap?level=rack&metric={metric}&rack_no={int(r['rack_no'])}"
            })

        metric_label, legend_gradient = metric_names(metric)
        level_label = "Container → Racks"
        breadcrumb = "Container → Racks • " + metric_label
        back_link = ""
        last_ts = query_one(
            "select ts from container_snapshot_10s where container_id=%s order by ts desc limit 1",
            (container_id,),
        )
        last_ts = last_ts["ts"].strftime("%H:%M:%S") if last_ts else "-"
        
        return templates.TemplateResponse(
            "heatmap_partial.html",
            {
              "request": request,
              "grid_cols": 5,
              "tiles": tiles,
              "metric_label": metric_label,
              "level_label": level_label,
              "vmin": f"{vmin:.2f}" if metric=="temp" else f"{vmin:.3f}",
              "vmax": f"{vmax:.2f}" if metric=="temp" else f"{vmax:.3f}",
              "legend_gradient": legend_gradient,
              "breadcrumb": breadcrumb,
              "back_link": back_link,
              "last_ts": last_ts,
            }
        )

    # 2) RACK -> module tiles
    if level == "rack":
        if rack_no is None:
            return HTMLResponse("<div class='card'>Select rack_no</div>")

        rows = query_all(
            """
            with latest as (
              select distinct on (cm.cell_id)
                cm.cell_id, cm.voltage, cm.temperature
              from cell_measurement cm
              join cell c on c.id=cm.cell_id
              join module m on m.id=c.module_id
              join rack r on r.id=m.rack_id
              where r.container_id=%s and r.rack_no=%s
              order by cm.cell_id, cm.ts desc
            )
            select m.module_no,
                   max(l.temperature) as max_temp,
                   min(l.voltage)     as min_v
            from latest l
            join cell c on c.id=l.cell_id
            join module m on m.id=c.module_id
            join rack r on r.id=m.rack_id
            where r.container_id=%s and r.rack_no=%s
            group by m.module_no
            order by m.module_no
            """,
            (container_id, rack_no, container_id, rack_no),
        )

        values = [float(r["max_temp"]) if metric == "temp" else float(r["min_v"]) for r in rows] or [0, 1]
        vmin, vmax = min(values), max(values)

        tiles = []
        for r in rows:
            val = float(r["max_temp"]) if metric == "temp" else float(r["min_v"])
            n = _norm(val, vmin, vmax)
            alpha = 0.12 + 0.68 * n
            badge_text, badge_class = badge_for(metric, val)
            tiles.append({
                "title": f"Module M{int(r['module_no']):02d}",
                "sub": f"Rack R{int(rack_no):02d} • Click module",
                "value": f"{val:.2f}" if metric == "temp" else f"{val:.3f}",
                "style": f"background: rgba(76,201,240,{alpha:.3f});",
                "style": tile_color(metric, n),
                "badge_text": badge_text,
                "badge_class": badge_class,
                "link": f"/ui/heatmap?level=module&metric={metric}&rack_no={int(rack_no)}&module_no={int(r['module_no'])}"
            })
            
        

        metric_label, legend_gradient = metric_names(metric)
        level_label = f"Rack R{rack_no:02d} → Modules"
        breadcrumb = f"Container → Rack R{rack_no:02d} → Modules • {metric_label}"
        back_link = f"/ui/heatmap?level=container&metric={metric}"
        last_ts = query_one(
            """
            select ts from rack_snapshot_10s s
            join rack r on r.id=s.rack_id
            where r.container_id=%s and r.rack_no=%s
            order by ts desc limit 1
            """,
            (container_id, rack_no),
        )
        last_ts = last_ts["ts"].strftime("%H:%M:%S") if last_ts else "-"
        return templates.TemplateResponse(
            "heatmap_partial.html",
            {
              "request": request,
              "grid_cols": 5,
              "tiles": tiles,
              "metric_label": metric_label,
              "level_label": level_label,
              "vmin": f"{vmin:.2f}" if metric=="temp" else f"{vmin:.3f}",
              "vmax": f"{vmax:.2f}" if metric=="temp" else f"{vmax:.3f}",
              "legend_gradient": legend_gradient,
              "breadcrumb": breadcrumb,
              "back_link": back_link,
              "last_ts": last_ts,
            }
        )

    # 3) MODULE -> cell tiles
    if level == "module":
        if rack_no is None or module_no is None:
            return HTMLResponse("<div class='card'>Select rack_no + module_no</div>")

        rows = query_all(
            """
            with latest as (
              select distinct on (cm.cell_id)
                cm.cell_id, cm.ts, cm.voltage, cm.temperature
              from cell_measurement cm
              join cell c on c.id=cm.cell_id
              join module m on m.id=c.module_id
              join rack r on r.id=m.rack_id
              where r.container_id=%s and r.rack_no=%s and m.module_no=%s
              order by cm.cell_id, cm.ts desc
            )
            select c.cell_no, c.cell_code, l.ts, l.voltage, l.temperature
            from latest l
            join cell c on c.id=l.cell_id
            order by c.cell_no
            """,
            (container_id, rack_no, module_no),
        )

        values = [float(r["temperature"]) if metric == "temp" else float(r["voltage"]) for r in rows] or [0, 1]
        vmin, vmax = min(values), max(values)

        tiles = []
        for r in rows:
            val = float(r["temperature"]) if metric == "temp" else float(r["voltage"])
            n = _norm(val, vmin, vmax)
            alpha = 0.10 + 0.75 * n
            badge_text, badge_class = badge_for(metric, val)
            tiles.append({
                "title": r["cell_code"],
                "sub": f"Cell {int(r['cell_no']):02d}",
                "value": f"{val:.2f}" if metric == "temp" else f"{val:.3f}",
                "style": f"background: rgba(76,201,240,{alpha:.3f});",
                "style": tile_color(metric, n),
                "badge_text": badge_text,
                "badge_class": badge_class,
                "link": f"/ui/cell/{r['cell_code']}"
            })
        
      

        metric_label, legend_gradient = metric_names(metric)
        level_label = f"Rack R{rack_no:02d} • Module M{module_no:02d} → Cells"
        breadcrumb = f"Container → Rack R{rack_no:02d} → Module M{module_no:02d} → Cells • {metric_label}"
        back_link = f"/ui/heatmap?level=rack&metric={metric}&rack_no={rack_no}"
        last_ts = query_one(
            """
            select cm.ts
            from cell_measurement cm
            join cell c on c.id=cm.cell_id
            join module m on m.id=c.module_id
            join rack r on r.id=m.rack_id
            where r.container_id=%s and r.rack_no=%s and m.module_no=%s
            order by cm.ts desc limit 1
            """,
            (container_id, rack_no, module_no),
        )
        last_ts = last_ts["ts"].strftime("%H:%M:%S") if last_ts else "-"
        
        return templates.TemplateResponse(
            "heatmap_partial.html",
            {
              "request": request,
              "grid_cols": 5,
              "tiles": tiles,
              "metric_label": metric_label,
              "level_label": level_label,
              "vmin": f"{vmin:.2f}" if metric=="temp" else f"{vmin:.3f}",
              "vmax": f"{vmax:.2f}" if metric=="temp" else f"{vmax:.3f}",
              "legend_gradient": legend_gradient,
              "breadcrumb": breadcrumb,
              "back_link": back_link,
              "last_ts": last_ts,
            }
        )

    return HTMLResponse("<div class='card'>Invalid level</div>")