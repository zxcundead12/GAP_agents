"""Resumable, journalled native setup of the adopted educational PAL case.

Direct user-authorized engineering setup, not an LLM approval receipt. Never
creates/resets a model, modifies original demo inputs, or repeats an unknown job.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
import re
from pathlib import Path
import sys
import time
import uuid

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from gap_agent.settings import env_values
from gap_integration.http_client import GapClient, ApiError, ClientError


def close(a, b):
    return math.isfinite(float(a)) and math.isclose(float(a), float(b), rel_tol=1e-7, abs_tol=1e-8)


def split(value):
    if not isinstance(value, str):
        raise ClientError("Bulk value must be text")
    return (value[:-1] if value.endswith("|") else value).split("|")


def compile_plan(case):
    pipes = {p["name"]: dict(p) for p in case["pipes"]}
    assert len(pipes) == 17 and sum(pipes[n]["length_m"] for n in ("PAL_S08a", "PAL_S08b")) == 350
    nodes, helpers = {}, []
    for source in case["sources"]:
        name = source["name"]
        suffix = name.removeprefix("PAL_")
        head = "PAL_WH_" + suffix
        nodes[head] = "JOINT"
        helpers.append({"name": "PAL_FEED_" + suffix, "from": name, "from_type": "WELL", "to": head, "to_type": "JOINT"})
        branch = [p for p in pipes.values() if p["from"] == name]
        assert len(branch) == 1
        branch[0]["from"] = head
    for valve in case["valves"]:
        vname = "PAL_" + valve["id"]
        upstream = valve["id"] == "V16a"
        joint = vname + ("_out" if upstream else "_in")
        nodes[vname], nodes[joint] = "VALVE", "JOINT"
        pipe = pipes[valve["pipe"]]
        if upstream:
            a, b = pipe["from"], joint
            pipe["from"] = joint
        else:
            a, b = joint, pipe["to"]
            pipe["to"] = joint
        helpers.extend([
            {"name": vname + "_A", "from": a, "from_type": "JOINT", "to": vname, "to_type": "VALVE"},
            {"name": vname + "_B", "from": vname, "from_type": "VALVE", "to": b, "to_type": "JOINT"},
        ])
    for name in nodes:
        assert len(name) <= 32
    return {"scope": "Educational native natural-flow well equivalents; not field calibrated",
            "source_case": "outputs/palyanovo_demo_case_v1/demo_case.json", "nodes": nodes,
            "physical_pipes": pipes, "pseudo_connectors": [e for e in helpers if not e["name"].startswith("PAL_V")],
            "inline_edges": [{**e, "representation": "inline_valve_end_relation_not_PIPE_object"} for e in helpers if e["name"].startswith("PAL_V")],
            "valves": [{**{k: v[k] for k in ("id", "label", "pipe", "scheme_observed_state", "demo_state")},
                        "native_name": "PAL_" + v["id"],
                        "native_representation": "inline VALVE enabled/disabled; no calibrated K applied"} for v in case["valves"]],
            "outlet": "PAL_OUT_SEP", "pressure_bar_abs": 8.0,
            "source_assumptions": {"reservoir_pressure_psig": 4000, "reservoir_temperature_F": 158,
                "PI_STB_day_psi": "0.30 * nominal_liquid_m3_d / 50; source capacity scaling, not calibration",
                "GOR_Sm3_per_Sm3": 40, "oil_API": 141.5 / 0.85 - 131.5, "gas_gravity": 0.75,
                "water_salinity": 0, "VLP_preset": "nat1", "provenance": "author educational assumptions"}}


class Run:
    def __init__(self, phase):
        self.cfg = env_values(PROJECT)
        self.c = GapClient(self.cfg["GAP_API_URL"], self.cfg["GAP_API_TOKEN"], timeout=15, quiet=True)
        self.folder = PROJECT / "outputs/palyanovo_native_v2"
        self.folder.mkdir(parents=True, exist_ok=True)
        case_path = PROJECT / 'outputs/palyanovo_demo_case_v1/demo_case.json'
        if not case_path.is_file():
            case_path = PROJECT / 'examples/palyanovo/reference/demo_case.json'
        self.case = json.loads(case_path.read_text(encoding='utf-8'))
        self.plan = compile_plan(self.case)
        self.plan["source_case"] = case_path.relative_to(PROJECT).as_posix()
        self.plan_path = self.folder / "native_plan.json"
        self.plan_path.write_text(json.dumps(self.plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:8]
        self.path = self.folder / (stamp + ".json")
        self.state = {"url": self.c.url, "phase": phase, "execution_mode": "direct_authorized_setup_not_LLM",
                      "model_reset": False, "actions": [], "status": "RUNNING"}
        self.owned = None

    def safe(self, value):
        text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
        for key in ("GAP_API_TOKEN", "GAP_LLM_API_KEY", "GROQ_API_KEY"):
            if self.cfg.get(key):
                text = text.replace(self.cfg[key], "[SECRET]")
        return text.replace(self.owned, "[SESSION]") if self.owned else text

    def save(self):
        self.path.write_text(self.safe(self.state) + "\n", encoding="utf-8")

    def job(self, body):
        action = {"request": body, "submitted_at": datetime.now(timezone.utc).isoformat(), "delivery": "SENDING_OUTCOME_UNCONFIRMED"}
        self.state["actions"].append(action)
        self.save()
        try:
            submitted = self.c.request("POST", "/v1/jobs", body)
            job_id = self.c.identifier(submitted, "job_id")
            action.update(job_id=job_id, delivery="ACCEPTED")
            self.save()
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                result = self.c.request("GET", "/v1/jobs/" + job_id)
                if result.get("status") in ("done", "failed"):
                    action.update(response=result, delivery="COMPLETED")
                    self.save()
                    label = body.get("name") or body.get("tag") or body.get("command_id") or body.get("from_name")
                    print(json.dumps({"n": len(self.state["actions"]), "op": body["op"], "target": label,
                                      "status": result["status"], "job_id": job_id}, ensure_ascii=False), flush=True)
                    if result["status"] != "done":
                        raise ClientError("Native job failed: " + self.c.safe(job_id) + " " + self.c.safe(result.get("result")))
                    return result.get("result", {})
                time.sleep(1)
            raise ClientError("Job still pending; no resubmission: " + job_id)
        except ApiError as exc:
            action.update(delivery="HTTP_REJECTED", http_status=exc.status)
            self.save()
            raise

    def get(self, tag):
        result = self.job({"op": "get", "tag": tag})
        if "value" not in result:
            raise ClientError("Missing native value for " + tag)
        return result["value"]

    def set(self, tag, value):
        self.job({"op": "set", "tag": tag, "value": value, "confirm": True})

    def inventory(self):
        fields = {}
        for field in ("Label", "ENDA.Label", "ENDB.Label", "PseudoPipe", "EmptyPipe"):
            fields[field] = split(self.get("GAP.MOD[0].PIPE[$]." + field))
        if len({len(v) for v in fields.values()}) != 1:
            raise ClientError("Unaligned pipe arrays")
        rows = [dict(zip(fields, values)) for values in zip(*fields.values())]
        labels = [r["Label"] for r in rows if r["Label"]]
        if any(v > 1 for v in Counter(labels).values()):
            raise ClientError("Duplicate pipe names")
        return rows

    def node_inventory(self):
        labels = split(self.get("GAP.MOD[0].EQUIP[$].Label"))
        types = split(self.get("GAP.MOD[0].EQUIP[$].TYPE"))
        if len(labels) != len(types):
            raise ClientError("Unaligned equipment inventory")
        pairs = [(n, t) for n, t in zip(labels, types) if n]
        names = [n for n, _ in pairs]
        if any(count > 1 for name, count in Counter(names).items() if name.startswith("PAL_")):
            raise ClientError("Duplicate PAL equipment labels")
        return dict(pairs)

    def link(self, edge):
        self.job({"op": "link_nodes", "from_type": edge.get("from_type", "JOINT"), "from_name": edge["from"],
                  "to_type": edge.get("to_type", "JOINT"), "to_name": edge["to"], "name": edge["name"]})

    def valve_ends(self, name):
        result = {}
        for field in ("EndA", "EndB"):
            raw = str(self.get("GAP.MOD[0].VALVE[{" + name + "}]." + field)).strip()
            match = re.fullmatch(r"GAP\.MOD\[(?:0|\{PROD\})\]\.JOINT\[\{([A-Za-z][A-Za-z0-9_]{0,31})\}\]", raw, re.IGNORECASE)
            if match:
                result[field] = match[1]
            elif re.fullmatch(r"PAL_[A-Za-z0-9_]+", raw):
                result[field] = raw
            elif raw in ("", "-1", "0"):
                result[field] = None
            else:
                raise ClientError("Unrecognized inline endpoint: " + name + " " + field)
        return result

    @staticmethod
    def match(row, edge):
        return row["ENDA.Label"] == edge["from"] and row["ENDB.Label"] == edge["to"]

    def topology(self):
        before = self.inventory()
        nodes = self.node_inventory()
        for source in self.case["sources"]:
            if nodes.get(source["name"]) != "WELL":
                raise ClientError("Missing source " + source["name"])
        if nodes.get("PAL_OUT_SEP") != "SEP":
            raise ClientError("Missing outlet separator")
        self.state["original_demo_edges"] = [r for r in before if not r["Label"].startswith("PAL_")]
        self.save()
        for name, kind in self.plan["nodes"].items():
            if name in nodes:
                if nodes[name] != kind:
                    raise ClientError("Wrong existing equipment type: " + name)
            else:
                self.job({"op": "add_node", "node_type": kind, "name": name})
                nodes[name] = kind
        known = {r["Label"]: r for r in before if r["Label"]}
        original = {p["name"]: p for p in self.case["pipes"]}
        for name, pipe in self.plan["physical_pipes"].items():
            row = known.get(name)
            if row and not self.match(row, pipe):
                if not self.match(row, original[name]):
                    raise ClientError("Unexpected physical pipe ends: " + name)
                self.job({"op": "unlink_nodes", "from_type": nodes[row["ENDA.Label"]], "from_name": row["ENDA.Label"],
                          "to_type": nodes[row["ENDB.Label"]], "to_name": row["ENDB.Label"], "confirm": True})
                row = None
            if row is None:
                self.link(pipe)
        for edge in self.plan["pseudo_connectors"]:
            row = known.get(edge["name"])
            if row:
                if not self.match(row, edge):
                    raise ClientError("Unexpected connector ends: " + edge["name"])
            else:
                self.link(edge)
        self.state["inline_valve_ends"] = {}
        for valve in self.plan["valves"]:
            name = valve["native_name"]
            edges = [e for e in self.plan["inline_edges"] if e["from"] == name or e["to"] == name]
            expected = {"EndA": next(e["from"] for e in edges if e["to"] == name),
                        "EndB": next(e["to"] for e in edges if e["from"] == name)}
            actual = self.valve_ends(name)
            for field, target in expected.items():
                if actual[field] is not None and actual[field] != target:
                    raise ClientError("Unexpected existing valve endpoint: " + name + " " + field)
                if actual[field] is None:
                    edge = next(e for e in edges if (e["from"] == target if field == "EndA" else e["to"] == target))
                    self.link(edge)
            if actual != expected:
                actual = self.valve_ends(name)
            if actual != expected:
                raise ClientError("Inline valve topology mismatch: " + name)
            self.state["inline_valve_ends"][name] = actual
        for valve in self.plan["valves"]:
            self.job({"op": "set_valve_state", "node_type": "VALVE", "name": valve["native_name"],
                      "enabled": valve["demo_state"] == "open", "confirm": True})
        after = self.inventory()
        final = {r["Label"]: r for r in after if r["Label"]}
        for edge in list(self.plan["physical_pipes"].values()) + self.plan["pseudo_connectors"]:
            if edge["name"] not in final or not self.match(final[edge["name"]], edge):
                raise ClientError("Final topology mismatch: " + edge["name"])
        demo = [r for r in after if not r["Label"].startswith("PAL_")]
        if demo != self.state["original_demo_edges"]:
            raise ClientError("Original demo topology changed")
        self.state.update(topology_verified=True, physical_pipe_count=17, connector_count=len(self.plan["pseudo_connectors"]),
                          inline_valve_relation_count=len(self.plan["inline_edges"]),
                          inventory_after=after)

    def geometry(self):
        rows = {r["Label"]: r for r in self.inventory() if r["Label"]}
        units = {field: str(self.get("GAP.MOD[0].PIPE[{PAL_S03}].Desc[1]." + field + ".UNITNAME")).strip()
                 for field in ("Length", "ID", "Roughness", "TVD")}
        if units != {"Length": "feet", "ID": "inches", "Roughness": "inches", "TVD": "feet"}:
            raise ClientError("Native unit system changed; revise conversions before writes")
        self.state["geometry_units"] = units
        self.state["verified_geometry"] = {}
        for name, pipe in self.plan["physical_pipes"].items():
            row = rows.get(name)
            if not row or not self.match(row, pipe) or int(row["PseudoPipe"]) != 0:
                raise ClientError("Physical topology not ready: " + name)
            if int(row["EmptyPipe"]) == 1:
                self.job({"op": "init_pipe_geometry", "node_type": "PIPE", "name": name,
                          "source_pipe": "Flowline 1", "confirm": True})
            prefix = "GAP.MOD[0].PIPE[{" + name + "}].Desc[1]."
            desired = {"Length": pipe["length_m"] / 0.3048, "ID": pipe["inner_diameter_mm"] / 25.4,
                       "Roughness": pipe["roughness_mm"] / 25.4, "TVD": 0.0}
            if name != "PAL_S03":
                for field in ("Length", "ID", "Roughness"):
                    self.set(prefix + field, desired[field])
            actual = {field: float(self.get(prefix + field)) for field in desired}
            datum = float(self.get(prefix.replace("Desc[1]", "Desc[0]") + "TVD"))
            if any(not close(actual[k], v) for k, v in desired.items()) or not close(datum, 0):
                raise ClientError("Geometry mismatch: " + name)
            self.state["verified_geometry"][name] = {"native": actual, "downstream_TVD": datum,
                "length_m": actual["Length"] * 0.3048, "ID_mm": actual["ID"] * 25.4,
                "roughness_mm": actual["Roughness"] * 25.4}
            self.save()
        final = {r["Label"]: r for r in self.inventory() if r["Label"]}
        if any(int(final[name]["EmptyPipe"]) != 0 for name in self.plan["physical_pipes"]):
            raise ClientError("Some physical pipe profiles remain empty")
        self.state["geometry_verified"] = True

    def sources(self):
        prefix = "GAP.MOD[0].WELL[{PAL_R_581}].IPR[0]."
        required_units = {"ResPres": "psig", "ResTemp": "degf", "PI": None, "GOR": None, "OilGravity": None, "WaterCut": None}
        units = {field: str(self.get(prefix + field + ".UNITNAME")).strip() for field in required_units}
        if units["ResPres"].lower() != "psig" or units["ResTemp"].lower().replace(" ", "") not in ("degf", "deg.f", "f", "°f"):
            raise ClientError("Unexpected P/T units")
        if "psi" not in units["PI"].lower() or "scf" not in units["GOR"].lower():
            raise ClientError("Unexpected PI/GOR units")
        if "api" not in units["OilGravity"].lower() or units["WaterCut"].lower() not in ("%", "percent"):
            raise ClientError("Unexpected oil gravity/water cut units")
        self.state["units"] = units
        self.state["source_inputs"] = {}
        for source in self.case["sources"]:
            name = source["name"]
            self.job({"op": "assign_vlp", "node_type": "WELL", "name": name, "preset": "nat1", "confirm": True})
            values = {"ResPres": 4000.0, "ResTemp": 158.0, "PI": 0.30 * source["nominal_liquid_m3_d"] / 50,
                      "GOR": 40 / 0.178107606679035, "WaterCut": source["water_cut_percent"],
                      "OilGravity": 141.5 / 0.85 - 131.5, "GasGravity": 0.75, "WaterSalinity": 0.0}
            for field, number in values.items():
                self.set("GAP.MOD[0].WELL[{" + name + "}].IPR[0]." + field, number)
            self.state["source_inputs"][name] = values
            self.save()
        self.verify_source_values()

    def verify_sources(self):
        candidates = []
        for path in sorted(self.folder.glob("20*.json")):
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("phase") == "sources" and row.get("url") == self.c.url and len(row.get("source_inputs", {})) == 7:
                candidates.append((path, row))
        if not candidates:
            raise ClientError("No fully acknowledged seven-source configuration to verify")
        path, previous = candidates[-1]
        self.state.update(phase="sources", verification_only=True, configuration_journal=str(path),
                          units=previous["units"], source_inputs=previous["source_inputs"])
        self.verify_source_values()

    def verify_source_values(self):
        labels = split(self.get("GAP.MOD[0].WELL[$].Label"))
        self.state["source_inputs_actual"] = {name: {} for name in self.state["source_inputs"]}
        for field in ("ResPres", "ResTemp", "PI", "GOR", "WaterCut", "OilGravity", "GasGravity", "WaterSalinity"):
            raw = split(self.get("GAP.MOD[0].WELL[$].IPR[0]." + field))
            if len(raw) == len(labels):
                by_name = dict(zip(labels, raw))
            else:
                by_name = {name: self.get("GAP.MOD[0].WELL[{" + name + "}].IPR[0]." + field) for name in self.state["source_inputs"]}
            for name, values in self.state["source_inputs"].items():
                if not close(by_name[name], values[field]):
                    # Bulk OpenServer output is six significant digits. Resolve
                    # a possible rounding difference with a full-precision scalar.
                    precise = self.get("GAP.MOD[0].WELL[{" + name + "}].IPR[0]." + field)
                    if not close(precise, values[field]):
                        raise ClientError("Source parameter mismatch: " + name + " " + field)
                    by_name[name] = precise
                self.state["source_inputs_actual"][name][field] = float(by_name[name])
        validity = split(self.get("GAP.MOD[0].WELL[$].IPR[0].ISLAYERVALID"))
        self.state["layer_validity"] = (dict(zip(labels, validity)) if len(validity) == len(labels) else
            {name: str(self.get("GAP.MOD[0].WELL[{" + name + "}].IPR[0].ISLAYERVALID")) for name in self.state["source_inputs"]})
        if any(str(self.state["layer_validity"][name]).strip() != "1" for name in self.state["source_inputs"]):
            raise ClientError("At least one PAL IPR is invalid")
        self.state["sources_verified"] = True

    def audit(self):
        rows = self.inventory()
        actual = {r["Label"]: r for r in rows if r["Label"]}
        for name, pipe in self.plan["physical_pipes"].items():
            row = actual.get(name)
            if not row or not self.match(row, pipe) or row["EmptyPipe"] != "0" or row["PseudoPipe"] != "0":
                raise ClientError("Physical pipe audit failed: " + name)
        for edge in self.plan["pseudo_connectors"]:
            row = actual.get(edge["name"])
            if not row or not self.match(row, edge) or row["PseudoPipe"] != "1":
                raise ClientError("Source connector audit failed: " + edge["name"])
        names = split(self.get("GAP.MOD[0].VALVE[$].Label"))
        disabled = split(self.get("GAP.MOD[0].VALVE[$].ISDISABLED"))
        if len(names) != len(disabled):
            raise ClientError("Unaligned valve state arrays")
        states = dict(zip(names, disabled))
        for valve in self.plan["valves"]:
            expected = "1" if valve["demo_state"] == "closed" else "0"
            if states.get(valve["native_name"]) != expected:
                raise ClientError("Valve state mismatch")
        pressure = float(self.get("GAP.MOD[0].SEP[{PAL_OUT_SEP}].SOLVERPRES[0]"))
        if not close(pressure, 101.33424140865927):
            raise ClientError("Outlet pressure changed")
        self.state.update(inventory=rows, valve_disabled_states=states, outlet_pressure_psig=pressure,
                          audit_verified=True, physical_pipes_verified=17, valves_verified=5)

    def solve(self):
        # Setup is complete only if the most recent successful phase of each type
        # has readback evidence on this endpoint. Never reuse stale failed results.
        phases = {}
        for path in sorted(self.folder.glob("20*.json")):
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("url") == self.c.url and row.get("status") == "SUCCESS":
                phases[row.get("phase")] = row
        for phase in ("topology", "geometry", "sources", "audit"):
            if phase not in phases:
                raise ClientError("Successful verified phase required before solve: " + phase)
        if self.state.get("agent_solve_job_id"):
            job_id = self.state["agent_solve_job_id"]
            result = self.c.request("GET", "/v1/jobs/" + job_id)
            self.state["agent_native_job_readback"] = result
            if result.get("status") != "done":
                raise ClientError("The confirmed agent solve did not complete successfully")
            self.state["solve_ack"] = result.get("result", {})
        else:
            self.state["solve_ack"] = self.job({"op": "run", "command_id": "solve_network"})
        for field in ("SolverStatus", "SolverStatusText"):
            self.state[field] = self.get("GAP.MOD[0]." + field)
        if str(self.state["SolverStatus"]).strip() != "0":
            raise ClientError("Native solver reports nonzero status")
        labels = split(self.get("GAP.MOD[0].WELL[$].Label"))
        self.state["well_results"] = {name: {} for name in labels}
        for field in ("Qoil", "Qwat", "Qgas"):
            raw = split(self.get("GAP.MOD[0].WELL[$].SOLVERRESULTS[0]." + field))
            if len(labels) != len(raw):
                raise ClientError("Unaligned solver results")
            for name, number in zip(labels, raw):
                number = float(number)
                if not math.isfinite(number) or abs(number) > 1e30:
                    raise ClientError("Undefined source flow")
                self.state["well_results"][name][field] = number
        self.state["outlet_results"] = {}
        self.state["result_units"] = {}
        for field in ("Qoil", "Qwat", "Qgas"):
            tag = "GAP.MOD[0].SEP[{PAL_OUT_SEP}].SOLVERRESULTS[0]." + field
            self.state["outlet_results"][field] = float(self.get(tag))
            self.state["result_units"][field] = self.get(tag + ".UNITNAME")
        for field, value in self.state["outlet_results"].items():
            total = sum(v[field] for name, v in self.state["well_results"].items() if name.startswith("PAL_"))
            tolerance = 1e-5 if field == "Qgas" else 0.02
            if not math.isfinite(value) or abs(value) >= 1e30 or not math.isclose(total, value, rel_tol=2e-5, abs_tol=tolerance):
                raise ClientError("PAL mass balance failed: " + field)
        if self.state["outlet_results"]["Qoil"] <= 0:
            raise ClientError("No positive PAL oil production; native connectivity alone is not hydraulic acceptance")
        if any(abs(value) > (1e-6 if field == "Qgas" else 0.01) for field, value in self.state["well_results"]["PAL_R_27"].items()):
            raise ClientError("Closed valve branch is flowing")
        self.state["engineering_checks"] = "PAL source sums match selected SEP; closed R27 branch zero; positive PAL oil"

    def run(self, phase):
        # Refuse to start another phase when a previous mutation has unknown delivery.
        for path in self.folder.glob("20*.json"):
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous.get("url") == self.c.url and any(a.get("delivery") in ("ACCEPTED", "SENDING_OUTCOME_UNCONFIRMED") for a in previous.get("actions", [])):
                raise ClientError("Pending/unknown prior job requires manual readback: " + str(path))
        self.save()
        try:
            self.c.health()
            self.owned = self.c.identifier(self.c.request("POST", "/v1/session"), "session_id")
            self.c.session_id = self.owned
            self.state["model_metadata"] = self.c.request("GET", "/v1/model")
            getattr(self, phase)()
            self.state["status"] = "SUCCESS"
        except (ClientError, ValueError, KeyError) as exc:
            self.state.update(status="STOPPED", error=str(exc))
        finally:
            if self.owned:
                try:
                    self.state["owned_session_closed"] = self.c.request("DELETE", "/v1/session")
                except ClientError as exc:
                    self.state["session_close_error"] = str(exc)
            self.save()
        print(self.safe({"status": self.state["status"], "error": self.state.get("error"), "journal": str(self.path)}), flush=True)
        return 0 if self.state["status"] == "SUCCESS" else 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, default=PROJECT)
    parser.add_argument("--agent-solve-job-id")
    parser.add_argument("--agent-run-id")
    parser.add_argument("phase", choices=("topology", "geometry", "sources", "verify_sources", "audit", "solve"))
    args = parser.parse_args()
    PROJECT = args.workspace.resolve()
    phase = args.phase
    runner = Run(phase)
    if args.agent_solve_job_id:
        if phase != "solve" or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.agent_solve_job_id):
            raise SystemExit("A valid existing job ID is accepted only for solve readback")
        runner.state.update(agent_solve_job_id=args.agent_solve_job_id, agent_run_id=args.agent_run_id,
                            native_solve_submitted_by_this_script=False)
    raise SystemExit(runner.run(phase))
