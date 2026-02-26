import time, random, math
from datetime import datetime, timezone
import requests

BASE = "http://localhost:8000"

def clamp(x, lo, hi):
    return max(lo, min(hi, x))

def main():
    # Demo structure (you can change to real like 25 racks, 11 modules, 28 cells, temp_stride=2/3)
    config = {
        "site_name": "DemoSite",
        "container_name": "Container-01",
        "racks": 10,
        "modules_per_rack": 10,
        "cells_per_module": 20,
        "temp_stride": 2     # IMPORTANT: 1 temp per 2 cells (covers customer requirement)
    }

    r = requests.post(f"{BASE}/api/topology/create_structure", json=config, timeout=60)
    print("topology:", r.status_code, r.text[:300])
    data = r.json()

    container_id = data["container_id"]
    cell_count = data["cells"]
    temp_stride = data["temp_stride"]
    inverter_id = data["inverter_id"]
    network_id = data["network_id"]

    print("container_id:", container_id, "cells:", cell_count, "temp_stride:", temp_stride)

    # get rack count from config
    rack_count = config["racks"]

    # asset ids (query once from DB via API-less method is hard; simplest: assume created in order)
    # We will fetch by hitting DB not possible; so we send placeholder IDs 1..3 AFTER reset.
    # If you don't reset often, you can quickly read from pgAdmin.
    asset_ids = [1, 2, 3]  # PV-01, WIND-01, LOAD-01

    while True:
        now = datetime.now(timezone.utc).isoformat()

        # Voltages per cell
        voltages = [clamp(random.normalvariate(3.25, 0.03), 2.8, 3.45) for _ in range(cell_count)]

        # Temperatures provided as "1 temp per N cells"
        temp_points = math.ceil(cell_count / temp_stride)
        temps_compact = [clamp(random.normalvariate(28.0, 2.0), 15.0, 60.0) for _ in range(temp_points)]

        soc = [clamp(random.normalvariate(55.0, 0.3), 0.0, 100.0) for _ in range(cell_count)]

        # inject demo faults
        hot_group = random.randint(0, temp_points - 1)
        temps_compact[hot_group] = 55.0
        voltages[random.randint(0, cell_count - 1)] = 2.90

        # 1) Cells bulk
        payload_cells = {
            "container_id": container_id,
            "ts": now,
            "voltages": voltages,
            "temperatures": temps_compact,  # shorter array (stride)
            "soc": soc
        }
        rr = requests.post(f"{BASE}/api/telemetry/cells/bulk", json=payload_cells, timeout=120)
        print("cells:", rr.status_code, rr.text[:120])

        # 2) Rack averages bulk
        rack_avg_temp = [clamp(random.normalvariate(29.0, 1.2), 15.0, 60.0) for _ in range(rack_count)]
        rack_min_v = [clamp(random.normalvariate(3.10, 0.03), 2.8, 3.3) for _ in range(rack_count)]
        rack_max_v = [clamp(random.normalvariate(3.35, 0.03), 3.1, 3.45) for _ in range(rack_count)]
        rack_soc = [clamp(random.normalvariate(55.0, 0.5), 0, 100) for _ in range(rack_count)]
        rack_soh = [clamp(random.normalvariate(92.0, 0.2), 50, 100) for _ in range(rack_count)]
        rack_iac = [clamp(random.normalvariate(110.0, 5.0), 0, 300) for _ in range(rack_count)]

        payload_racks = {
            "container_id": container_id,
            "ts": now,
            "avg_temp": rack_avg_temp,
            "min_v": rack_min_v,
            "max_v": rack_max_v,
            "soc": rack_soc,
            "soh": rack_soh,
            "current_ac": rack_iac
        }
        rr2 = requests.post(f"{BASE}/api/telemetry/racks/bulk", json=payload_racks, timeout=60)
        print("racks:", rr2.status_code, rr2.text[:120])

        # 3) Inverter
        inv = {
            "inverter_id": inverter_id,
            "ts": now,
            "dc_bus_v": 980.0 + random.uniform(-5, 5),
            "dc_current": 120.0 + random.uniform(-8, 8),
            "ac_voltage": 400.0 + random.uniform(-2, 2),
            "ac_current": 110.0 + random.uniform(-6, 6),
            "frequency": 50.0 + random.uniform(-0.05, 0.05),
            "temp": 35.0 + random.uniform(-2, 2)
        }
        requests.post(f"{BASE}/api/telemetry/inverter", json=inv, timeout=30)

        # 4) Network
        net = {
            "network_id": network_id,
            "ts": now,
            "grid_voltage": 400.0 + random.uniform(-2, 2),
            "frequency": 50.0 + random.uniform(-0.05, 0.05)
        }
        requests.post(f"{BASE}/api/telemetry/network", json=net, timeout=30)

        # 5) Assets (PV/Wind/Consumer)
        pv_kw = 250.0 + random.uniform(-20, 20)
        wind_kw = 180.0 + random.uniform(-15, 15)
        load_kw = 320.0 + random.uniform(-25, 25)

        assets = {
            "ts": now,
            "items": [
                {"asset_id": asset_ids[0], "p_kw": pv_kw},
                {"asset_id": asset_ids[1], "p_kw": wind_kw},
                {"asset_id": asset_ids[2], "p_kw": load_kw}
            ]
        }
        requests.post(f"{BASE}/api/telemetry/assets/bulk", json=assets, timeout=30)

        time.sleep(10)

if __name__ == "__main__":
    main()