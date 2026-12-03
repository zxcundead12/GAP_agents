"""Build a portable engineering packet from actual native readback journals."""
import csv
from datetime import datetime
import hashlib
from html import escape
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "outputs/palyanovo_native_v2"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def items(value):
    return (value[:-1] if value.endswith("|") else value).split("|")


def main():
    plan = load(FOLDER / "native_plan.json")
    records = [(p, load(p)) for p in sorted(FOLDER.glob("20*.json"))]
    phases = {}
    latest = {}
    for path, row in records:
        latest[row["phase"]] = (path, row)
        if row.get("status") == "SUCCESS":
            phases[row["phase"]] = (path, row)
    geometry = phases.get("geometry", (None, {}))[1]
    sources = phases.get("sources", (None, {}))[1]
    audit = phases.get("audit", (None, {}))[1]
    solve = latest.get("solve", (None, {}))[1]
    accepted = solve.get("status") == "SUCCESS" and bool(solve.get("engineering_checks"))
    participation_path = FOLDER / "source_participation.json"
    participation = load(participation_path) if participation_path.exists() else {}
    actual_sources = sources.get("source_inputs_actual", {})
    if sources and not actual_sources:
        labels = next(items(a["response"]["result"]["value"]) for a in sources["actions"] if a["request"].get("tag") == "GAP.MOD[0].WELL[$].Label")
        for action in sources["actions"]:
            tag = action["request"].get("tag", "")
            if tag.startswith("GAP.MOD[0].WELL[$].IPR[0].") and tag.split(".")[-1] in sources["source_inputs"]["PAL_R_581"]:
                field = tag.split(".")[-1]
                values = items(action["response"]["result"]["value"])
                assert len(values) == len(labels)
                for name, value in zip(labels, values):
                    if name.startswith("PAL_"):
                        actual_sources.setdefault(name, {})[field] = float(value)
    export = {"schema_version": "palyanovo-native-evidence/2.0", "generated_local": datetime.now().isoformat(),
              "native_url": next(iter(latest.values()))[1]["url"],
              "status": "NATIVE_EDUCATIONAL_SOLVE_VERIFIED" if accepted else "SETUP_OR_SOLVE_INCOMPLETE",
              "field_calibrated": False, "teacher_approval_claimed": False,
              "setup_execution": "direct authorized script, not LLM-generated native commands",
              "source_assumptions": plan["source_assumptions"],
              "physical_pipe_count": 17, "configured_pipe_count": len(geometry.get("verified_geometry", {})),
              "physical_pipe_geometry": geometry.get("verified_geometry", {}),
              "physical_pipe_connections": {n: {k: p[k] for k in ("from", "to")} for n, p in plan["physical_pipes"].items()},
              "source_IPR_readback": actual_sources, "source_IPR_units": sources.get("units", {}),
              "valve_disabled_states": audit.get("valve_disabled_states", {}),
              "valve_endpoints": phases.get("topology", (None, {}))[1].get("inline_valve_ends", {}),
              "native_PIPE_inventory": audit.get("inventory", []),
              "native_solve_status": solve.get("status", "NOT_RUN"), "native_solve_error": solve.get("error"),
              "native_solve_job_id": solve.get("agent_solve_job_id") or next((a.get("job_id") for a in solve.get("actions", []) if a["request"]["op"] == "run"), None),
              "agent_run_id": solve.get("agent_run_id"),
              "source_participation": participation,
              "outlet": "PAL_OUT_SEP", "outlet_pressure_psig": audit.get("outlet_pressure_psig"),
              "outlet_results": solve.get("outlet_results", {}) if accepted else {},
              "flow_units": solve.get("result_units", {}) if accepted else {},
              "well_results": solve.get("well_results", {}) if accepted else {},
              "checks": {"geometry": geometry.get("geometry_verified", False), "sources": sources.get("sources_verified", False),
                         "audit": audit.get("audit_verified", False), "solver_and_balance": accepted},
              "evidence": [{"path": str(p.relative_to(ROOT)), "phase": r["phase"], "status": r.get("status"),
                            "sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for p, r in records]}
    (FOLDER / "export.json").write_text(json.dumps(export, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (FOLDER / "pipes.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=("name", "from", "to", "length_m", "ID_mm", "roughness_mm", "status"))
        writer.writeheader()
        for name, pipe in plan["physical_pipes"].items():
            actual = geometry.get("verified_geometry", {}).get(name, {})
            writer.writerow({"name": name, "from": pipe["from"], "to": pipe["to"],
                             **{k: actual.get(k, "") for k in ("length_m", "ID_mm", "roughness_mm")},
                             "status": "READBACK_VERIFIED" if actual else "NOT_VERIFIED"})
    with (FOLDER / "sources.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        fields = ("name", "ResPres", "ResTemp", "PI", "WaterCut", "GOR", "OilGravity", "GasGravity", "WaterSalinity")
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for name, values in actual_sources.items():
            writer.writerow({"name": name, **values})

    def table(headers, rows):
        return "<table><thead><tr>" + "".join("<th>" + escape(str(h)) + "</th>" for h in headers) + "</tr></thead><tbody>" + "".join(
            "<tr>" + "".join("<td>" + escape(str(v)) + "</td>" for v in row) + "</tr>" for row in rows) + "</tbody></table>"

    pipe_table = table(("Труба", "От", "До", "L, м", "ID, мм", "ε, мм"),
        [(n, p["from"], p["to"], round(geometry.get("verified_geometry", {}).get(n, {}).get("length_m", 0), 3),
          round(geometry.get("verified_geometry", {}).get(n, {}).get("ID_mm", 0), 3),
          round(geometry.get("verified_geometry", {}).get(n, {}).get("roughness_mm", 0), 6)) for n, p in plan["physical_pipes"].items()])
    flow_table = table(("Источник", "Qoil", "Qwat", "Qgas"),
        [(n, *[v[k] for k in ("Qoil", "Qwat", "Qgas")]) for n, v in export["well_results"].items() if n.startswith("PAL_")])
    valve_table = table(("Клапан", "Принятое состояние", "Нативный ISDISABLED"),
        [(v["label"], v["demo_state"], audit.get("valve_disabled_states", {}).get(v["native_name"], "не проверено")) for v in plan["valves"]])
    text = ("Пальяновский фрагмент: нативная проверка GAP\n\n" + export["status"] + "\n"
        + "Подтверждённая геометрия: " + str(export["configured_pipe_count"]) + "/17 труб.\n"
        + "Проверенные источники: " + str(len(actual_sources)) + "/7.\n"
        + "Выход: PAL_OUT_SEP, принято 8 бар абсолютных.\n"
        + "Последний расчёт: " + export["native_solve_status"] + "; job=" + str(export["native_solve_job_id"]) + "\n"
        + ("Результат: " + json.dumps(export["outlet_results"], ensure_ascii=False) + "\nЕдиницы: " + json.dumps(export["flow_units"], ensure_ascii=False) + "\n" if accepted else "Причина остановки: " + str(export["native_solve_error"]) + "\n")
        + "\nСценарий учебный. Давления, PI, флюид и плоский профиль приняты автором; промысловая калибровка отсутствует. "
        + "Параметры источников: P=4000 psig (около 276.8 бар абс.), T=158 F (70 C), nat1, PI масштабирован по условной мощности источника. "
        + "Это отдельный нативный сценарий; он не воспроизводит численные расходы автономной изотермической оценки v1. "
        + "Клапан №16 открыт в учебном рабочем сценарии; в исходном чертеже он закрыт. №22/1 закрыт. Коэффициент K=0.2 из автономной оценки в нативные клапаны не переносился. "
        + "При открытом пути Р-581 имеет нулевой расход; источник включён и не маскирован. Его характеристика IPR/VLP требует отдельного анализа. "
        + "Трубы WELL→JOINT представлены через отдельные устьевые узлы; встроенные клапаны связаны посредством EndA/EndB, а не фиктивных PIPE.\n")
    (FOLDER / "report.txt").write_text(text, encoding="utf-8")
    title = "Расчёт подтверждён для учебного сценария" if accepted else "Подготовка или расчёт не завершены"
    html = "<!doctype html><meta charset='utf-8'><title>GAP — Пальяновский фрагмент</title><style>body{font:16px Segoe UI,sans-serif;max-width:1200px;margin:40px auto;padding:0 24px;color:#213044}table{border-collapse:collapse;width:100%;margin:16px 0 32px}th,td{border:1px solid #d5deea;padding:9px;text-align:left}th{background:#edf2f8}pre{white-space:pre-wrap;background:#f4f6fa;padding:20px;line-height:1.55}.state{padding:18px;border-left:5px solid #307f69;background:#eef7f3}h2{margin-top:32px}</style>"
    html += "<h1>Пальяновский фрагмент в GAP</h1><p class='state'>" + escape(title) + "</p><pre>" + escape(text) + "</pre>"
    if (FOLDER / "native_topology.png").exists():
        html += "<h2>Проверенная схема соединений</h2><a href='native_topology.png'><img src='native_topology.png' style='max-width:100%' alt='Фактические физические и служебные связи GAP'></a>"
    html += "<h2>Проверенная геометрия физических труб</h2>" + pipe_table + "<h2>Клапаны</h2>" + valve_table
    html += "<h2>Нативные расходы источников</h2><p>Единицы: " + escape(json.dumps(export["flow_units"], ensure_ascii=False)) + "</p>" + flow_table
    html += "<p>Полные запросы и ответы сохранены в JSON-журналах; export.json содержит их пути и SHA-256. Подтверждение плана агента выполняется пользователем отдельно.</p>"
    (FOLDER / "report.html").write_text(html, encoding="utf-8")
    print(json.dumps({"report": str(FOLDER / "report.html"), "status": export["status"], "configured_pipes": export["configured_pipe_count"],
                      "verified_sources": len(actual_sources), "outlet_results": export["outlet_results"]}, ensure_ascii=False))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, default=ROOT)
    ROOT = parser.parse_args().workspace.resolve()
    FOLDER = ROOT / "outputs/palyanovo_native_v2"
    main()
