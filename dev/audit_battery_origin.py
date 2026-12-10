"""Audit battery electricity visibility and an optional source-data decomposition.

This diagnostic never changes package matrices or Brightway inventories. With
``--project``, it tests a first-electricity-supply boundary in a source database:
all electricity purchases by non-electricity activities are cut, while complete
electricity supplier LCIA factors retain their original upstream inventories.
Results are per kg of traded battery, not per kWh of battery capacity.
"""

import argparse
import ast
import csv
import json
from pathlib import Path

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

ROOT = Path(__file__).resolve().parents[1]
METHOD = ("EF v3.1", "climate change", "global warming potential (GWP100)")
GRID_PRODUCTS = {
    f"electricity, {voltage} voltage": f"electricity, {voltage} voltage"
    for voltage in ("high", "medium", "low")
}
INDUSTRY_PRODUCTS = {
    **GRID_PRODUCTS,
    "electricity, medium voltage, aluminium industry": "electricity, medium voltage",
    "electricity, medium voltage, cobalt industry": "electricity, medium voltage",
}
CHEMISTRIES = (
    "LFP",
    "NCA",
    "NMC111",
    "NMC532",
    "NMC622",
    "NMC811",
    "NMC955",
    "LTO",
    "Li-O2",
    "Li-S",
    "SiB",
)


def is_electricity(node):
    """Identify electricity output, excluding electricity storage capacity."""
    return (
        node.get("unit") == "kilowatt hour"
        and node.get("reference product", "").startswith("electricity")
        and "capacity" not in node.get("reference product", "")
    )


def packaged_audit():
    """Count explicit battery processes and electricity suppliers per chemistry."""
    folder = ROOT / "carculator_utils/data/IAM"
    with (folder / "dict_inputs_A_matrix.csv").open() as handle:
        labels = []
        for row in csv.reader(handle, delimiter=";"):
            if len(row) == 3:
                row[1] = ast.literal_eval(row[1])
            labels.append(tuple(row))
    index = {label: i for i, label in enumerate(labels)}
    manifest = json.loads((folder / "build_manifest.json").read_text())
    foreground = {index[tuple(row["label"])] for row in manifest["foreground"]}
    matrix = sparse.load_npz(folder / "A_matrix.npz").tocsc()
    results = []
    for chemistry in CHEMISTRIES:
        matches = [
            i
            for i, label in enumerate(labels)
            if label[0].startswith("market for battery,") and chemistry in label[0]
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected one packaged battery market: {chemistry}")
        pending, seen = matches.copy(), set()
        while pending:
            column = pending.pop()
            if column in seen:
                continue
            seen.add(column)
            if column in foreground:
                pending.extend(int(r) for r in matrix[:, column].indices if r != column)
        electricity = [
            i
            for i in seen
            if len(labels[i]) == 4
            and is_electricity(
                {"unit": labels[i][2], "reference product": labels[i][3]}
            )
        ]
        results.append(
            {
                "chemistry": chemistry,
                "explicit_processes": len(seen & foreground),
                "visible_electricity_suppliers": len(electricity),
            }
        )
    return {"bundle_project": manifest["project"], "chemistries": results}


def source_audit(project, database):
    """Test additive reconstruction and country substitution in source data."""
    import bw2calc as bc
    import bw2data as bd

    try:
        from scikits.umfpack import splu as source_splu
    except ImportError:
        source_splu = splu

    if project not in bd.projects:
        raise ValueError(f"Missing existing project: {project}")
    previous = bd.projects.current
    try:
        bd.projects.set_current(project, writable=False)
        if database not in bd.databases or METHOD not in bd.methods:
            raise ValueError("Required source database or EF v3.1 method absent")
        nodes = list(bd.Database(database))

        def unique(name, product, location):
            matches = [
                n
                for n in nodes
                if n.get("name") == name
                and n.get("reference product") == product
                and n.get("location") == location
            ]
            if len(matches) != 1:
                raise ValueError(f"Expected one source activity: {name}, {location}")
            return matches[0]

        roots = [
            unique(
                f"market for battery, Li-ion, {c}, rechargeable",
                f"battery, Li-ion, {c}, rechargeable",
                "GLO",
            )
            for c in ("NMC811", "LFP")
        ]
        lca = bc.LCA({roots[0].id: 1}, METHOD)
        lca.lci()
        lca.lcia()
        matrix = lca.technosphere_matrix.astype(np.float64).tocsc()
        print(f"Source technosphere: {matrix.shape}", flush=True)
        direct = np.asarray(
            (lca.characterization_matrix @ lca.biosphere_matrix).sum(axis=0)
        ).ravel()
        full_scores = source_splu(matrix.T.tocsc()).solve(direct)
        np.testing.assert_allclose(
            full_scores[lca.dicts.product[roots[0].id]], lca.score, rtol=1e-8
        )
        electricity_ids = {n.id for n in nodes if is_electricity(n)}
        rows = {lca.dicts.product[i] for i in electricity_ids if i in lca.dicts.product}
        columns = {
            lca.dicts.activity[i] for i in electricity_ids if i in lca.dicts.activity
        }
        coo = matrix.tocoo()
        mask = np.isin(coo.row, list(rows)) & ~np.isin(coo.col, list(columns))
        removed = sparse.csc_matrix(
            (coo.data[mask], (coo.row[mask], coo.col[mask])), shape=matrix.shape
        )
        solver = source_splu((matrix - removed).tocsc())
        products = {
            v: bd.get_node(id=k) for k, v in lca.dicts.product.items() if v in rows
        }
        results = []
        for root in roots:
            demand = np.zeros(matrix.shape[0])
            demand[lca.dicts.product[root.id]] = 1
            supply = solver.solve(demand)
            quantities = -removed @ supply
            residual = float(direct @ supply)
            original = float(full_scores @ demand)
            reconstructed = float(residual + full_scores @ quantities)
            if not np.isfinite([original, reconstructed, residual]).all():
                raise ValueError("Nonfinite decomposition scores")
            lca.redo_lcia({root.id: 1})
            np.testing.assert_allclose(original, lca.score, rtol=1e-8, atol=1e-10)
            np.testing.assert_allclose(reconstructed, original, rtol=1e-8, atol=1e-10)
            by_voltage = {}
            countries = {}
            industrial_countries = {}
            retained_special_electricity = {}
            for row, node in products.items():
                q = float(quantities[row])
                if abs(q) > 1e-12:
                    product = node.get("reference product")
                    by_voltage[product] = by_voltage.get(product, 0) + q
                    if product not in INDUSTRY_PRODUCTS:
                        retained_special_electricity[product] = (
                            retained_special_electricity.get(product, 0) + q
                        )
            for country in ("CN", "FR"):
                replacement = full_scores.copy()
                industrial_replacement = full_scores.copy()
                for row, node in products.items():
                    if abs(quantities[row]) <= 1e-12:
                        continue
                    product = node.get("reference product")
                    if product in retained_special_electricity:
                        continue
                    target_product = INDUSTRY_PRODUCTS[product]
                    voltage = target_product.removeprefix("electricity, ")
                    candidates = [
                        n
                        for n in nodes
                        if n.get("location") == country
                        and n.get("reference product") == target_product
                        and n.get("name")
                        in (
                            f"market for electricity, {voltage}",
                            f"market group for electricity, {voltage}",
                        )
                    ]
                    if len(candidates) != 1:
                        raise ValueError(
                            f"Ambiguous national market: {country}, {product}"
                        )
                    target_score = full_scores[lca.dicts.product[candidates[0].id]]
                    industrial_replacement[row] = target_score
                    if product in GRID_PRODUCTS:
                        replacement[row] = target_score
                countries[country] = float(residual + replacement @ quantities)
                industrial_countries[country] = float(
                    residual + industrial_replacement @ quantities
                )
            results.append(
                {
                    "activity": [
                        root.get(k) for k in ("name", "reference product", "location")
                    ],
                    "activity_key": list(root.key),
                    "original_kg_co2e_per_kg_battery": original,
                    "reconstructed_kg_co2e_per_kg_battery": reconstructed,
                    "residual_kg_co2e_per_kg_battery": residual,
                    "electricity_kwh_per_kg_battery": by_voltage,
                    "retained_special_electricity_kwh_per_kg_battery": retained_special_electricity,
                    "national_market_substitution_kg_co2e_per_kg_battery": countries,
                    "national_and_industrial_substitution_kg_co2e_per_kg_battery": industrial_countries,
                }
            )
        return {
            "project": project,
            "database": database,
            "method": METHOD,
            "unit": bd.Method(METHOD).metadata["unit"],
            "boundary": "first electricity supplier; original full electricity LCIA factors",
            "results": results,
        }
    finally:
        bd.projects.set_current(previous, writable=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project")
    parser.add_argument("--database", default="ecoinvent-3.12-cutoff")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = {"packaged": packaged_audit()}
    if args.project:
        report["source_prototype"] = source_audit(args.project, args.database)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
