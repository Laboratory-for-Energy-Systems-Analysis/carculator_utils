"""Independently calculate complete exported vehicle LCIs above Brightway sources.

The destination project is read-only. Exported foregrounds are assembled into
private sparse matrices; no importer or database is written. This checks all
supported impact categories, including the explicit custom noise factors.
"""

import argparse
import contextlib
import importlib
import io
import json
from pathlib import Path

import numpy as np
from compile_iam_matrices import activity_index, load_factors, load_methods
from iam_matrix_tools import activity_label, flow_label, load_labels, unit
from scipy import sparse
from scipy.sparse.linalg import splu

ROOT = Path(__file__).resolve().parents[1]
CASES = [
    ("carculator", "Car", "Medium", "BEV", {}),
    ("carculator_bus", "Bus", "13m-city", "BEV-depot", {}),
    ("carculator_truck", "Truck", "40t", "BEV", {"cycle": "Regional delivery"}),
    ("carculator_two_wheeler", "TwoWheeler", "Motorcycle 11-35kW", "BEV", {}),
]


def source_context(bd, database):
    """Load source matrices and exact source/biosphere/method identities once."""
    import bw2calc as bc

    activities = activity_index(bd.Database(database))
    first = next(iter(bd.Database(database)))
    lca = bc.LCA({first.id: 1})
    lca.load_lci_data()
    entries = load_methods(
        bd, ROOT / "carculator_utils/data/lcia/dict_impact_categories.csv"
    )
    factors = load_factors(bd, entries)
    nodes = list(bd.Database("ecoinvent-3.12-biosphere"))
    flows = [flow_label(node) for node in nodes]
    positions = {flow: i for i, flow in enumerate(flows)}
    ids = {node.id: i for i, node in enumerate(nodes)}
    folder = ROOT / "carculator_utils/data/IAM"
    labels = load_labels(folder / "dict_inputs_A_matrix.csv")
    noise = [
        label for label in labels if len(label) == 3 and label[0].startswith("noise, ")
    ]
    for label in noise:
        positions[label] = len(flows)
        flows.append(label)
    coo = lca.biosphere_matrix.tocoo()
    old_to_new = {row: ids[node_id] for node_id, row in lca.dicts.biosphere.items()}
    biosphere = sparse.csc_matrix(
        (coo.data, ([old_to_new[int(r)] for r in coo.row], coo.col)),
        shape=(len(flows), lca.technosphere_matrix.shape[1]),
    )
    cfs, categories = {}, {}
    for group in dict.fromkeys(e.group for e in entries):
        selected = [i for i, e in enumerate(entries) if e.group == group]
        coefficients = np.zeros((len(selected), len(flows)))
        for row, idx in enumerate(selected):
            for node_id, amount in factors[idx].items():
                if node_id in ids:
                    coefficients[row, ids[node_id]] = amount
        key = "_".join(group)
        bundled = sparse.load_npz(folder / f"B_matrix_{key}_static.npz").tocsc()
        for label in noise:
            coefficients[:, positions[label]] = (
                bundled[:, labels.index(label)].toarray().ravel()
            )
        cfs[group] = coefficients
        categories[group] = [entries[i].category.category for i in selected]
    return lca, activities, positions, biosphere, cfs, categories


def exported_scores(context, data, family):
    """Solve a foreground directly from its exported exchanges, including residuals."""
    lca, source, flows, biosphere, cfs, categories = context
    base = lca.technosphere_matrix.tocoo()
    count = base.shape[0]
    local = {activity_label(activity): count + i for i, activity in enumerate(data)}
    if len(local) != len(data):
        raise ValueError("Duplicate exported activity identities")
    rows, cols, values = base.row.tolist(), base.col.tolist(), base.data.tolist()
    emit = biosphere.tocoo()
    erows, ecols, evals = emit.row.tolist(), emit.col.tolist(), emit.data.tolist()
    for i, activity in enumerate(data):
        column = count + i
        for exchange in activity["exchanges"]:
            amount = float(exchange["amount"])
            if exchange["type"] == "biosphere":
                label = (
                    exchange["name"],
                    tuple(exchange["categories"]),
                    unit(exchange["unit"]),
                )
                if label not in flows:
                    raise ValueError(f"Unresolved exported elementary flow: {label}")
                erows.append(flows[label])
                ecols.append(column)
                evals.append(amount)
            elif exchange["type"] == "production":
                rows.append(column)
                cols.append(column)
                values.append(amount)
            else:
                label = activity_label(exchange)
                if label in local:
                    row = local[label]
                else:
                    matches = source.get(label, [])
                    if len(matches) != 1:
                        raise ValueError(
                            f"Unresolved/ambiguous exported supplier: {label}"
                        )
                    row = lca.dicts.product[matches[0].id]
                rows.append(row)
                cols.append(column)
                values.append(-amount)
    shape = count + len(data)
    matrix = sparse.csc_matrix((values, (rows, cols)), shape=(shape, shape))
    emissions = sparse.csc_matrix(
        (evals, (erows, ecols)), shape=(biosphere.shape[0], shape)
    )
    transports = [
        activity_label(a)
        for a in data
        if a["name"].startswith(f"transport, {family}, ")
    ]
    demands = np.zeros((shape, len(transports)))
    for col, key in enumerate(transports):
        demands[local[key], col] = 1
    solver = splu(matrix, permc_spec="MMD_AT_PLUS_A")
    supply = solver.solve(demands)
    for _ in range(3):
        supply += solver.solve(demands - matrix @ supply)
    inventory = emissions @ supply
    return transports, {group: cf @ inventory for group, cf in cfs.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--database", default="carculator-ei312-premise254-static")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    import bw2data as bd

    if args.project not in bd.projects:
        raise ValueError(f"Missing existing project: {args.project}")
    previous = bd.projects.current
    records = []
    try:
        bd.projects.set_current(args.project, writable=False)
        context = source_context(bd, args.database)
        for package, prefix, size, powertrain, kwargs in CASES:
            module = importlib.import_module(package)
            inputs = getattr(module, prefix + "InputParameters")()
            inputs.static()
            _, array = module.fill_xarray_from_input_parameters(
                inputs,
                scope={
                    "size": [size],
                    "powertrain": [powertrain],
                    "year": [2020, 2030],
                },
            )
            for origin in ("CN", "FR", "source"):
                with contextlib.redirect_stdout(io.StringIO()):
                    model = getattr(module, prefix + "Model")(
                        array, country="CH", energy_storage={"origin": origin}, **kwargs
                    )
                    model.set_all()
                    inventories = {
                        group: getattr(module, "Inventory" + prefix)(
                            model,
                            scenario="static",
                            method=group[0],
                            indicator=group[1],
                        )
                        for group in context[4]
                    }
                    inventory = inventories[("recipe", "midpoint")]
                    exported = inventory.export_lci(
                        format="bw2io", ecoinvent_version="3.12"
                    )
                for year, importer in zip([2020, 2030], exported):
                    transports, scores = exported_scores(
                        context, importer.data, model.vehicle_type
                    )
                    errors = {}
                    for group, observed in scores.items():
                        result = (
                            inventories[group]
                            .calculate_impacts()
                            .sel(size=size, powertrain=powertrain, year=year)
                            .sum("impact")
                        )
                        expected = result.sel(
                            impact_category=context[5][group]
                        ).values.ravel()
                        assert len(transports) == 1
                        np.testing.assert_allclose(
                            observed[:, 0],
                            expected,
                            rtol=2e-6,
                            atol=1e-10,
                            err_msg=f"Exported/runtime mismatch: {package}/{origin}/{year}/{group}",
                        )
                        errors["_".join(group)] = float(
                            np.max(
                                abs(observed[:, 0] - expected) / (1e-10 + abs(expected))
                            )
                        )
                    records.append(
                        {
                            "package": package,
                            "origin": origin,
                            "year": year,
                            "exported_activities": len(importer.data),
                            "maximum_relative_errors": errors,
                        }
                    )
                    print(f"Verified export: {package}, {origin}, {year}", flush=True)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(
                {
                    "project": args.project,
                    "database": args.database,
                    "functional_unit": "one vehicle kilometre",
                    "checks": records,
                },
                indent=2,
            )
            + "\n"
        )
    finally:
        bd.projects.set_current(previous, writable=False)


if __name__ == "__main__":
    main()
