"""Offline screening model. No GAP/OpenServer/HTTP calls; stdlib only.

Homogeneous gas/oil/water flow, frozen phase split, constant effective viscosity,
isothermal ideal-gas-volume scaling with constant Z, no slip, no acceleration.
This is NOT the GAP solver or a calibrated field multiphase correlation.
"""
import copy
import json
import math
from pathlib import Path


def friction_factor(reynolds, relative_roughness):
    if reynolds <= 0:
        return 0.0
    laminar = 64.0 / reynolds
    if reynolds <= 2000:
        return laminar
    f = 0.03
    for _ in range(50):
        updated = (-2 * math.log10(relative_roughness / 3.7 + 2.51 / (reynolds * math.sqrt(f)))) ** -2
        if abs(updated - f) < 1e-12:
            break
        f = updated
    if reynolds >= 4000:
        return updated
    # Explicit educational closure in the uncertain transitional regime.
    weight = (reynolds - 2000) / 2000
    return (1 - weight) * laminar + weight * updated


def solve(case, *, scale=1.0, roughness_mm=None, viscosity_mpas=None,
          gas_oil_ratio=None, outlet_bar_abs=None, valve_changes=None,
          external_liquid_m3_d=0.0, split=None, max_step_m=20.0):
    pipes = copy.deepcopy(case["pipes"])
    if split is not None:
        by_name = {pipe["name"]: pipe for pipe in pipes}
        by_name["PAL_S08a"]["length_m"], by_name["PAL_S08b"]["length_m"] = split
    states = {v["id"]: v["demo_state"] for v in case["valves"]}
    states.update(valve_changes or {})
    closed = {v["pipe"] for v in case["valves"] if states[v["id"]] == "closed"}
    loss_k = {}
    for valve in case["valves"]:
        if states[valve["id"]] == "open":
            loss_k[valve["pipe"]] = loss_k.get(valve["pipe"], 0) + valve["open_K_equivalent"]
    all_nodes = {p[key] for p in pipes for key in ("from", "to")}
    root = case["boundaries"]["outlet"]["name"]
    adjacency = {name: [] for name in all_nodes}
    for pipe in pipes:
        if pipe["name"] not in closed:
            adjacency[pipe["from"]].append((pipe["to"], pipe))
            adjacency[pipe["to"]].append((pipe["from"], pipe))
    parent, parent_pipe, order = {root: None}, {}, [root]
    for node in order:
        for neighbor, pipe in adjacency[node]:
            if neighbor == parent[node]:
                continue
            if neighbor in parent:
                raise ValueError("The reference solver requires a tree.")
            parent[neighbor] = node
            parent_pipe[neighbor] = pipe
            order.append(neighbor)
    fluid = case["reference_model"]["fluid"]
    gor = case["fluid_design_seeds"]["producing_GOR_Sm3_per_Sm3_oil"] if gas_oil_ratio is None else gas_oil_ratio
    local = {node: [0.0, 0.0, 0.0] for node in all_nodes}
    source_results = []
    feeds = copy.deepcopy(case["sources"]) + [{
        "name": "PAL_Uz_30_boundary", "nominal_liquid_m3_d": external_liquid_m3_d,
        "water_cut_percent": 60.0,
    }]
    for source in feeds:
        connected = source["name"] in parent
        rate = source["nominal_liquid_m3_d"] * scale if connected else 0.0
        water = rate * source["water_cut_percent"] / 100
        oil = rate - water
        local[source["name"]] = [oil, water, oil * gor]
        source_results.append({"name": source["name"], "connected_to_outlet": connected,
                               "liquid_m3_d": rate, "oil_m3_d": oil, "water_m3_d": water,
                               "gas_Sm3_d": oil * gor})
    cumulative = copy.deepcopy(local)
    for node in reversed(order[1:]):
        for phase in range(3):
            cumulative[parent[node]][phase] += cumulative[node][phase]
    p_out = case["boundaries"]["outlet"]["pressure_bar_abs"] if outlet_bar_abs is None else outlet_bar_abs
    assert p_out > 0 and scale >= 0
    pressure = {root: p_out * 1e5}
    pipe_results = {}
    for node in order[1:]:
        pipe = parent_pipe[node]
        oil, water, gas = [q / 86400 for q in cumulative[node]]
        q_liquid = oil + water
        mass = oil * fluid["oil_density_kg_m3"] + water * fluid["water_density_kg_m3"] + gas * fluid["gas_density_standard_kg_m3"]
        diameter = pipe["inner_diameter_mm"] / 1000
        area = math.pi * diameter**2 / 4
        mu = (fluid["effective_viscosity_mPa_s"] if viscosity_mpas is None else viscosity_mpas) / 1000
        epsilon = (pipe["roughness_mm"] if roughness_mm is None else roughness_mm) / 1000
        reynolds = mass * diameter / (area * mu) if mass else 0.0
        factor = friction_factor(reynolds, epsilon / diameter)
        gas_constant = gas * fluid["gas_Z"] * fluid["temperature_K"] / fluid["standard_temperature_K"] * fluid["standard_pressure_Pa"]

        def q_at(p):
            return q_liquid + gas_constant / p

        def derivative(p):
            return factor * mass * q_at(p) / (2 * diameter * area**2)

        p_down = pressure[parent[node]]
        velocity_down = q_at(p_down) / area
        density_down = mass / q_at(p_down) if mass else 0.0
        p = p_down + loss_k.get(pipe["name"], 0) * density_down * velocity_down**2 / 2
        steps = max(1, math.ceil(pipe["length_m"] / max_step_m))
        dx = pipe["length_m"] / steps
        for _ in range(steps):
            k1 = derivative(p)
            k2 = derivative(p + dx * k1 / 2)
            k3 = derivative(p + dx * k2 / 2)
            k4 = derivative(p + dx * k3)
            p += dx * (k1 + 2 * k2 + 2 * k3 + k4) / 6
        pressure[node] = p
        assert math.isfinite(p) and p >= p_down
        pipe_results[pipe["name"]] = {
            "flow_from": node, "flow_to": parent[node],
            "oil_m3_d": cumulative[node][0], "water_m3_d": cumulative[node][1],
            "gas_Sm3_d": cumulative[node][2],
            "liquid_m3_d": sum(cumulative[node][:2]),
            "pressure_from_bar_abs": p / 1e5,
            "pressure_to_bar_abs": p_down / 1e5,
            "max_mixture_velocity_m_s": velocity_down,
            "Re": reynolds, "darcy_f": factor,
            "transition_regime": 2000 < reynolds < 4000,
        }
    balances = copy.deepcopy(local)
    for node in order[1:]:
        for phase in range(3):
            balances[node][phase] -= cumulative[node][phase]
            balances[parent[node]][phase] += cumulative[node][phase]
    for phase in range(3):
        balances[root][phase] -= cumulative[root][phase]
    residual = max(abs(value) for values in balances.values() for value in values)
    for pipe in pipes:
        if pipe["name"] not in pipe_results:
            pipe_results[pipe["name"]] = {"closed_or_isolated": True, "liquid_m3_d": 0.0, "gas_Sm3_d": 0.0}
    for source in source_results:
        source["pressure_bar_abs"] = pressure.get(source["name"], 0) / 1e5 if source["name"] in pressure else None
    oil, water, gas = cumulative[root]
    return {
        "solver": "LOCAL_HOMOGENEOUS_SCREENING_NOT_GAP",
        "outlet_liquid_m3_d": oil + water, "outlet_oil_m3_d": oil,
        "outlet_water_m3_d": water, "outlet_gas_Sm3_d": gas,
        "outlet_pressure_bar_abs": p_out,
        "max_pressure_bar_abs": max(pressure.values()) / 1e5,
        "max_mixture_velocity_m_s": max((p.get("max_mixture_velocity_m_s", 0) for p in pipe_results.values()), default=0),
        "max_phase_balance_residual_per_day": residual,
        "sources": source_results, "pipes": pipe_results,
        "physical_pipe_count": len(pipes), "closed_pipes": sorted(closed),
        "status": "NO_FEED_TO_OUTLET" if oil + water == 0 else "SCREENING_CALCULATED",
    }


def run_checks(case):
    cases = {
        "DEMO_BASE": {},
        "SELECTED_SCHEME_VALVES": {"valve_changes": {"V16": "closed"}},
        "CLOSE_K417": {"valve_changes": {"V21": "closed"}},
        "CLOSE_TRUNK_16A": {"valve_changes": {"V16a": "closed"}},
        "RATES_MINUS_20_PERCENT": {"scale": 0.8},
        "RATES_PLUS_20_PERCENT": {"scale": 1.2},
        "ROUGHNESS_0_045_MM": {"roughness_mm": 0.045},
        "ROUGHNESS_0_2_MM": {"roughness_mm": 0.2},
        "VISCOSITY_20_MPA_S": {"viscosity_mpas": 20.0},
        "NO_FREE_GAS_LIMIT": {"gas_oil_ratio": 0.0},
        "OUTLET_12_BAR_ABS": {"outlet_bar_abs": 12.0},
        "EXTERNAL_FEED_200_M3_D": {"external_liquid_m3_d": 200.0},
        "S08_SPLIT_100_PLUS_250": {"split": (100, 250)},
        "HALF_INTEGRATION_STEP": {"max_step_m": 10.0},
        "OPEN_R27": {"valve_changes": {"V22_1": "open"}},
    }
    results = {name: solve(case, **args) for name, args in cases.items()}
    base = results["DEMO_BASE"]
    tests = {
        "all_phase_balances_close": all(r["max_phase_balance_residual_per_day"] < 1e-8 for r in results.values()),
        "base_liquid_balance_1660": abs(base["outlet_liquid_m3_d"] - 1660) < 1e-8,
        "base_oil_balance_757_5": abs(base["outlet_oil_m3_d"] - 757.5) < 1e-8,
        "closed_r27_zero_flow": next(s for s in base["sources"] if s["name"] == "PAL_R_27")["liquid_m3_d"] == 0,
        "v16_isolates_three_upstream_sources": {s["name"] for s in results["SELECTED_SCHEME_VALVES"]["sources"] if not s["connected_to_outlet"]} == {"PAL_K_416", "PAL_K_418", "PAL_R_581", "PAL_R_27"},
        "scheme_selected_liquid_balance_910": abs(results["SELECTED_SCHEME_VALVES"]["outlet_liquid_m3_d"] - 910) < 1e-8,
        "closed_trunk_detected": results["CLOSE_TRUNK_16A"]["status"] == "NO_FEED_TO_OUTLET",
        "physical_pipes_preserved_with_closed_valves": all(r["physical_pipe_count"] == 17 for r in results.values()),
        "pressure_increases_with_rate": results["RATES_MINUS_20_PERCENT"]["max_pressure_bar_abs"] < base["max_pressure_bar_abs"] < results["RATES_PLUS_20_PERCENT"]["max_pressure_bar_abs"],
        "pressure_increases_with_roughness": results["ROUGHNESS_0_045_MM"]["max_pressure_bar_abs"] < base["max_pressure_bar_abs"] < results["ROUGHNESS_0_2_MM"]["max_pressure_bar_abs"],
        "pressure_increases_with_viscosity": results["VISCOSITY_20_MPA_S"]["max_pressure_bar_abs"] > base["max_pressure_bar_abs"],
        "external_feed_conserved": abs(results["EXTERNAL_FEED_200_M3_D"]["outlet_liquid_m3_d"] - 1860) < 1e-8,
        "s08_total_length_350": sum(p["length_m"] for p in case["pipes"] if p["name"] in ("PAL_S08a", "PAL_S08b")) == 350,
        "s08_split_invariance": abs(results["S08_SPLIT_100_PLUS_250"]["max_pressure_bar_abs"] - base["max_pressure_bar_abs"]) < 1e-3,
        "integration_step_converged": abs(results["HALF_INTEGRATION_STEP"]["max_pressure_bar_abs"] - base["max_pressure_bar_abs"]) < 1e-3,
        "opening_r27_restores_40_m3_d": abs(results["OPEN_R27"]["outlet_liquid_m3_d"] - 1700) < 1e-8,
    }
    if not all(tests.values()):
        raise AssertionError([name for name, passed in tests.items() if not passed])
    return {"solver": "LOCAL_HOMOGENEOUS_SCREENING_NOT_GAP", "GAP_execution_performed": False,
            "checks": tests, "passed": sum(tests.values()), "total": len(tests), "cases": results}


if __name__ == "__main__":
    folder = Path(__file__).resolve().parent
    spec = json.loads((folder / "demo_case.json").read_text(encoding="utf-8"))
    checks = run_checks(spec)
    (folder / "reference_checks.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    base = checks["cases"]["DEMO_BASE"]
    print(json.dumps({"passed": checks["passed"], "total": checks["total"], "solver": checks["solver"],
                      "base": {key: base[key] for key in ("outlet_liquid_m3_d", "outlet_oil_m3_d", "max_pressure_bar_abs", "max_mixture_velocity_m_s")}}, ensure_ascii=False, indent=2))
