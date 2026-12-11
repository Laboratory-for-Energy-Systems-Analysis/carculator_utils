"""Compile compact, exportable battery LCI with replaceable upstream electricity.

Run against the certified static and prospective databases from rebuild_iam.py.
Existing IAM matrices are read for independent parity checks and never modified.
"""

import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path

import numpy as np
from battery_matrix_tools import (
    BATTERY_STAGES,
    battery_stage,
    decompose_electricity,
    stage_electricity,
    stage_source_inventory,
)
from compile_iam_matrices import (
    activity_index,
    load_factors,
    load_methods,
    load_policy,
    migration_chain,
)
from iam_matrix_tools import activity_label, flow_label, load_labels, resolve_activity
from rebuild_iam import PREMISE_VERSION, database_plan
from scipy import sparse
from scipy.sparse.linalg import splu

ROOT = Path(__file__).resolve().parents[1]
MARKETS = {
    "NMC-111": "market for battery, Li-ion, NMC111, rechargeable, prismatic",
    "NMC-532": "market for battery, Li-ion, NMC532, rechargeable",
    "NMC-622": "market for battery, Li-ion, NMC622",
    "NMC-811": "market for battery, Li-ion, NMC811, rechargeable, prismatic",
    "NMC-955": "market for battery, Li-ion, NMC955",
    "LFP": "market for battery, Li-ion, LFP, rechargeable, prismatic",
    "NCA": "market for battery, Li-ion, NCA, rechargeable, prismatic",
    "LTO": "market for battery, Li-ion, LTO",
    "Li-O2": "market for battery, Li-oxygen, Li-O2",
    "Li-S": "market for battery, Li-sulfur, Li-S",
    "SiB": "market for battery, Sodium-ion, SiB",
}
VOLTAGES = {
    f"electricity, {v} voltage": code
    for v, code in (("high", "HV"), ("medium", "MV"), ("low", "LV"))
}
VOLTAGES.update(
    {
        "electricity, medium voltage, aluminium industry": "MV",
        "electricity, medium voltage, cobalt industry": "MV",
    }
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def battery_foreground(bd, index, lca, markets, roots, chain, overrides):
    """Clone the shipped fixed battery recipes above an untouched scenario.

    Packaged B factors already include full scenario supplier lifecycles. A
    separate foreground layer preserves that boundary without altering any
    supplier's internal recipe or double counting its characterized inventory.
    """
    folder = ROOT / "carculator_utils/data/IAM"
    labels = load_labels(folder / "dict_inputs_A_matrix.csv")
    positions = {label: i for i, label in enumerate(labels)}
    packaged = sparse.load_npz(folder / "A_matrix.npz").tocsc()
    manifest = json.loads((folder / "build_manifest.json").read_text())
    foreground = {positions[tuple(r["label"])]: r for r in manifest["foreground"]}
    pending = [positions[label] for label in markets if positions[label] in foreground]
    needed = set()
    while pending:
        column = pending.pop()
        if column in needed:
            continue
        needed.add(column)
        pending.extend(
            int(r)
            for r in packaged[:, column].indices
            if r in foreground and r != column
        )
    matrix = lca.technosphere_matrix.tocoo()
    count = matrix.shape[0]
    clones = {old: count + i for i, old in enumerate(sorted(needed))}
    nodes = sorted(bd.Database("ecoinvent-3.12-biosphere"), key=lambda n: n["code"])
    flows = [flow_label(node) for node in nodes]
    if len(flows) != len(set(flows)):
        raise ValueError("Ambiguous source elementary-flow identities")
    flow_indices = {node.id: i for i, node in enumerate(nodes)}
    by_label = {flow: i for i, flow in enumerate(flows)}
    emission = lca.biosphere_matrix.tocoo()
    canonical_rows = {
        row: flow_indices[node_id] for node_id, row in lca.dicts.biosphere.items()
    }
    erows = [canonical_rows[int(r)] for r in emission.row]
    ecols, evals = emission.col.tolist(), emission.data.tolist()
    rows, cols, values = matrix.row.tolist(), matrix.col.tolist(), matrix.data.tolist()
    suppliers = {}
    for old, column in clones.items():
        for row, amount in zip(packaged[:, old].indices, packaged[:, old].data):
            label = labels[row]
            if row in clones:
                rows.append(clones[row])
                cols.append(column)
                values.append(float(amount))
            elif len(label) == 3:
                erows.append(by_label[label])
                ecols.append(column)
                evals.append(-float(amount))
            else:
                if label not in suppliers:
                    targets, _ = resolve_activity(label, index, chain, overrides)
                    suppliers[label] = [
                        (lca.dicts.product[index[target][0].id], weight)
                        for target, weight in targets
                    ]
                for target, weight in suppliers[label]:
                    rows.append(target)
                    cols.append(column)
                    values.append(float(amount) * weight)
    size = count + len(clones)
    augmented = sparse.csc_matrix((values, (rows, cols)), shape=(size, size))
    biosphere = sparse.csc_matrix((evals, (erows, ecols)), shape=(len(flows), size))
    demands = np.zeros((size, len(markets)))
    for col, (market, root) in enumerate(zip(markets, roots)):
        demands[clones.get(positions[market], lca.dicts.product[root.id]), col] = 1
    electricity_clones = {
        new: labels[old][3]
        for old, new in clones.items()
        if len(labels[old]) == 4
        and labels[old][2] == "kilowatt hour"
        and labels[old][3].startswith("electricity")
        and "capacity" not in labels[old][3]
    }
    clone_stages = {}
    for old, new in clones.items():
        label = labels[old]
        # Fixed recipes need not exist as activities in the scenario. Only
        # borrow industry metadata when the recorded source is available.
        source = tuple(foreground[old]["source_label"])
        targets = index.get(source, ())
        classifications = (
            targets[0].get("classifications", ()) if len(targets) == 1 else ()
        )
        clone_stages[new] = battery_stage(label, classifications)
    return (
        augmented,
        biosphere,
        demands,
        flows,
        flow_indices,
        electricity_clones,
        clone_stages,
    )


def compile_database(bd, database, markets, entries, factors):
    """Decompose all chemistries and characterize the residual with exact CFs."""
    import bw2calc as bc

    def factorize(matrix):
        return splu(matrix, permc_spec="MMD_AT_PLUS_A")

    index = activity_index(bd.Database(database))
    _, overrides, _ = load_policy()
    chain, _ = migration_chain()
    roots = []
    for label in markets:
        targets, _ = resolve_activity(label, index, chain, overrides)
        if len(targets) != 1 or targets[0][1] != 1:
            raise ValueError(f"Expected one battery source: {label}")
        roots.append(index[targets[0][0]][0])
    lca = bc.LCA({roots[0].id: 1})
    lca.load_lci_data()
    (
        matrix,
        biosphere,
        demands,
        flows,
        flow_indices,
        electricity_clones,
        clone_stages,
    ) = battery_foreground(bd, index, lca, markets, roots, chain, overrides)
    nodes = list(bd.Database(database))
    electricity = [
        n
        for n in nodes
        if n.get("unit") == "kilowatt hour"
        and n.get("reference product", "").startswith("electricity")
        and "capacity" not in n.get("reference product", "")
    ]
    electricity_rows = {lca.dicts.product[n.id] for n in electricity}
    electricity_columns = {lca.dicts.activity[n.id] for n in electricity}
    electricity_rows.update(electricity_clones)
    electricity_columns.update(electricity_clones)
    replaced = {
        lca.dicts.product[n.id]: VOLTAGES[n["reference product"]]
        for n in electricity
        if n["reference product"] in VOLTAGES
    }
    replaced.update(
        {
            row: VOLTAGES[product]
            for row, product in electricity_clones.items()
            if product in VOLTAGES
        }
    )
    residual, quantities, original, removed, cut_supply, solve_inventory = (
        decompose_electricity(
            matrix,
            biosphere,
            demands,
            electricity_rows,
            electricity_columns,
            replaced,
            factorize=factorize,
            return_boundary=True,
        )
    )
    characterized, source_scores, cf_arrays = {}, {}, {}
    for group in dict.fromkeys(entry.group for entry in entries):
        selected = [i for i, e in enumerate(entries) if e.group == group]
        cf = np.zeros((len(selected), len(flows)))
        for row, entry_index in enumerate(selected):
            for node_id, amount in factors[entry_index].items():
                if node_id in flow_indices:
                    cf[row, flow_indices[node_id]] = amount
        key = "_".join(group)
        characterized[key] = cf @ residual
        source_scores[key] = cf @ original
        cf_arrays[key] = cf
    demand = np.zeros((3, len(roots)))
    for row, voltage in replaced.items():
        demand[["HV", "MV", "LV"].index(voltage)] += quantities[row]
    consumer_stages = ["other"] * matrix.shape[1]
    for node in nodes:
        consumer_stages[lca.dicts.activity[node.id]] = battery_stage(
            activity_label(node), node.get("classifications", ())
        )
    for col, stage in clone_stages.items():
        consumer_stages[col] = stage
    by_stage = stage_electricity(removed, cut_supply, replaced, consumer_stages)
    np.testing.assert_allclose(by_stage.sum(axis=0), demand, rtol=1e-8, atol=1e-10)
    source_stages = stage_source_inventory(
        removed, cut_supply, replaced, consumer_stages, solve_inventory
    )
    np.testing.assert_allclose(
        residual + source_stages.sum(axis=0), original, rtol=1e-7, atol=1e-11
    )
    return (
        flows,
        residual,
        demand,
        by_stage,
        source_stages,
        characterized,
        source_scores,
        cf_arrays,
    )


def verify_packaged_scores(folder, labels, markets, plan, source):
    """Compare every battery with the unchanged shipped A/B bundle."""
    matrix = sparse.load_npz(folder / "A_matrix.npz").tocsc()
    demands = np.zeros((len(labels), len(markets)))
    for col, market in enumerate(markets):
        demands[labels.index(market), col] = 1
    supply = splu(matrix).solve(demands)
    suffix = "static" if plan["static"] else f"remind_{plan['pathway']}_{plan['year']}"
    errors = {}
    for group in ("ef_midpoint", "recipe_midpoint", "recipe_endpoint"):
        expected = sparse.load_npz(folder / f"B_matrix_{group}_{suffix}.npz") @ supply
        observed = source["source_scores_" + group]
        np.testing.assert_allclose(
            observed,
            expected,
            rtol=5e-6,
            atol=1e-11,
            err_msg=f"Source differs from packaged battery scores: {plan['name']}/{group}",
        )
        errors[group] = float(
            np.max(abs(observed - expected) / (1e-11 + abs(expected)))
        )
    return errors


def write_stage_resource(
    output, metadata, records, electricity, source, source_inventory=None
):
    """Bind stage quantities to the exact aggregate resource they reconcile to."""
    sidecar = {
        "schema": 1,
        "battery_resource_sha256": metadata["resource_sha256"],
        "stages": list(BATTERY_STAGES),
        "backgrounds": [
            {
                key: record[key]
                for key in ("scenario", "year", "database", "build_sha256")
                if key in record
            }
            for record in records
        ],
        "classifier_sha256": digest(ROOT / "dev/battery_matrix_tools.py"),
        "source": source,
        "electricity": electricity.tolist(),
    }
    if source_inventory is not None:
        resource = output / "stage_source.npz"
        np.savez_compressed(resource, inventory=source_inventory)
        sidecar["source_inventory_sha256"] = digest(resource)
    (output / "stages.json").write_text(json.dumps(sidecar, indent=2) + "\n")


def write_stages_for_shipped_resource(
    output, records, electricity, flows, source_inventory
):
    """Publish stage attribution without replacing the existing aggregate LCI."""
    folder = ROOT / "carculator_utils/data/battery_supply"
    metadata = json.loads((folder / "metadata.json").read_text())
    resource = folder / "inventories.npz"
    if digest(resource) != metadata["resource_sha256"]:
        raise ValueError("Shipped battery inventory checksum mismatch.")
    for key in ("scenario", "year", "database"):
        if [r[key] for r in records] != [r[key] for r in metadata["backgrounds"]]:
            raise ValueError(f"Rebuilt battery background {key} does not match.")
    if list(MARKETS) != metadata["chemistries"] or flows != metadata["flows"]:
        raise ValueError("Rebuilt battery chemistry or biosphere index does not match.")
    with np.load(resource, allow_pickle=False) as shipped:
        np.testing.assert_allclose(
            electricity.sum(axis=1), shipped["electricity"], rtol=1e-8, atol=1e-10
        )
        original = shipped["residual_inventory"] + source_inventory.sum(axis=1)
        for group in metadata["categories"]:
            np.testing.assert_allclose(
                shipped["cf_" + group] @ original,
                shipped["source_scores_" + group],
                rtol=5e-6,
                atol=1e-11,
            )
    write_stage_resource(
        output,
        metadata,
        records,
        electricity,
        "Certified ecoinvent 3.12 cutoff and premise scenario builds; "
        "first-boundary kWh reconciled to the shipped voltage totals.",
        source_inventory,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--compile-one",
        help="Compile one certified database checkpoint without publishing resources",
    )
    mode.add_argument(
        "--stage-resource-only",
        action="store_true",
        help="Write stages.json against the unchanged shipped aggregate inventory",
    )
    args = parser.parse_args()
    import bw2data as bd

    if args.project not in bd.projects:
        raise ValueError(f"Missing existing project: {args.project}")
    previous = bd.projects.current
    try:
        bd.projects.set_current(args.project, writable=False)
        folder = ROOT / "carculator_utils/data/IAM"
        labels = load_labels(folder / "dict_inputs_A_matrix.csv")
        iam_hashes = {
            name: digest(folder / name)
            for name in (
                "A_matrix.npz",
                "dict_inputs_A_matrix.csv",
                "build_manifest.json",
            )
        }
        markets = [
            next(label for label in labels if label[0] == name)
            for name in MARKETS.values()
        ]
        entries = load_methods(
            bd, ROOT / "carculator_utils/data/lcia/dict_impact_categories.csv"
        )
        factors = load_factors(bd, entries)
        args.output.mkdir(parents=True, exist_ok=True)
        cache = args.workspace / "battery-compilation"
        cache.mkdir(parents=True, exist_ok=True)
        records = []
        all_arrays = {}
        stage_arrays = []
        stage_sources = []
        reference_flows, cf_reference = None, None
        for plan in database_plan():
            name = plan["name"]
            if args.compile_one and name != args.compile_one:
                continue
            report = args.workspace / "database-reports" / (name + ".json")
            built = json.loads(report.read_text())
            if (
                not built.get("written")
                or built["project"] != args.project
                or built["premise_version"] != PREMISE_VERSION
                or built["static"] != plan["static"]
                or built["scenario"]
                != {
                    "model": "remind",
                    "pathway": plan["pathway"],
                    "year": plan["year"],
                }
            ):
                raise ValueError(f"Uncertified database: {name}")
            path = cache / (name + ".npz")
            metadata_path = cache / (name + ".json")
            current = (
                json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
            )
            if (
                args.resume
                and path.exists()
                and current.get("iam_resource_hashes") != iam_hashes
            ):
                raise ValueError(
                    f"Battery checkpoint belongs to a different IAM bundle: {path}. Recompile without --resume."
                )
            if (
                not args.resume
                or not path.exists()
                or current.get("compiler_schema") != 4
                or current.get("classifier_sha256")
                != digest(ROOT / "dev/battery_matrix_tools.py")
            ):
                print(f"Compiling battery supply: {name}", flush=True)
                (
                    flows,
                    residual,
                    demand,
                    by_stage,
                    source_inventory,
                    scores,
                    source_scores,
                    cfs,
                ) = compile_database(bd, name, markets, entries, factors)
                arrays = {
                    "residual_inventory": residual,
                    "electricity": demand,
                    "electricity_by_stage": by_stage,
                    "stage_source_inventory": source_inventory,
                }
                arrays.update({"scores_" + k: v for k, v in scores.items()})
                arrays.update(
                    {"source_scores_" + k: v for k, v in source_scores.items()}
                )
                arrays.update({"cf_" + k: v for k, v in cfs.items()})
                np.savez_compressed(path, **arrays)
                metadata_path.write_text(
                    json.dumps(
                        {
                            "flows": flows,
                            "build_sha256": digest(report),
                            "compiler_schema": 4,
                            "classifier_sha256": digest(
                                ROOT / "dev/battery_matrix_tools.py"
                            ),
                            "iam_resource_hashes": iam_hashes,
                        }
                    )
                )
            info = json.loads(metadata_path.read_text())
            if info["build_sha256"] != digest(report):
                raise ValueError(f"Stale source compilation: {path}")
            if args.compile_one:
                with np.load(path, allow_pickle=False) as source:
                    errors = verify_packaged_scores(
                        folder, labels, markets, plan, source
                    )
                print(f"Packaged-source parity: {errors}", flush=True)
                print(f"Battery checkpoint ready: {path}", flush=True)
                return
            if reference_flows is None:
                reference_flows = info["flows"]
            if reference_flows != info["flows"]:
                raise ValueError("Source biosphere ordering changed between scenarios")
            with np.load(path, allow_pickle=False) as source:
                errors = verify_packaged_scores(folder, labels, markets, plan, source)
                for key in source.files:
                    if key == "electricity_by_stage":
                        stage_arrays.append(source[key].copy())
                    elif key == "stage_source_inventory":
                        stage_sources.append(source[key].copy())
                    elif key.startswith("cf_"):
                        if cf_reference is None:
                            cf_reference = {}
                        if key in cf_reference:
                            np.testing.assert_array_equal(
                                cf_reference[key], source[key]
                            )
                        cf_reference[key] = source[key].copy()
                    else:
                        all_arrays.setdefault(key, []).append(source[key].copy())
            records.append(
                {
                    "scenario": "static" if plan["static"] else plan["pathway"],
                    "year": plan["year"],
                    "database": name,
                    "build_sha256": digest(report),
                    "packaged_score_relative_errors": errors,
                }
            )
        arrays = {key: np.stack(values) for key, values in all_arrays.items()}
        stage_electricity = np.stack(stage_arrays)
        stage_source = np.stack(stage_sources)
        if args.stage_resource_only:
            write_stages_for_shipped_resource(
                args.output, records, stage_electricity, reference_flows, stage_source
            )
            print(
                f"Compiled stage resource against shipped totals: {args.output}",
                flush=True,
            )
            return
        arrays.update(cf_reference)
        resource = args.output / "inventories.npz"
        np.savez_compressed(resource, **arrays)
        metadata = {
            "schema": 1,
            "complete": True,
            "ecoinvent_version": "3.12",
            "system_model": "cutoff",
            "premise_version": importlib.metadata.version("premise"),
            "packages": {
                name: importlib.metadata.version(name)
                for name in ("premise", "bw2data", "bw2calc", "numpy", "scipy")
            },
            "functional_unit": "one kilogram of traded battery",
            "chemistries": list(MARKETS),
            "markets": markets,
            "voltages": ["HV", "MV", "LV"],
            "flows": reference_flows,
            "backgrounds": records,
            "categories": {
                "_".join(group): [
                    e.category.category for e in entries if e.group == group
                ]
                for group in dict.fromkeys(e.group for e in entries)
            },
            "replaced_products": VOLTAGES,
            "retained_electricity": "Other electricity products, including captive mining, recovered electricity and railway supply, retain complete source inventories.",
            "boundary": "First electricity supplier on every upstream path; generator lifecycles retain their original upstream electricity.",
            "resource_sha256": digest(resource),
            "compiler_sha256": digest(Path(__file__)),
            "matrix_helpers_sha256": digest(ROOT / "dev/battery_matrix_tools.py"),
            "inventory_parity": {
                "relative_tolerance": 1e-7,
                "absolute_tolerance": 1e-11,
                "scope": "all source elementary flows and all eleven battery demands",
            },
            "iam_resource_hashes": iam_hashes,
        }
        (args.output / "metadata.json").write_text(
            json.dumps(metadata, indent=2) + "\n"
        )
        write_stage_resource(
            args.output,
            metadata,
            records,
            stage_electricity,
            "Certified ecoinvent 3.12 cutoff and premise scenario builds",
            stage_source,
        )
        print(f"Compiled complete battery resources: {args.output}", flush=True)
    finally:
        bd.projects.set_current(previous, writable=False)


if __name__ == "__main__":
    main()
