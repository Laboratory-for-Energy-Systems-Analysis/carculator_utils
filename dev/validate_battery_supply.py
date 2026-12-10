"""Record offline before/after vehicle and unit-battery origin comparisons."""

import argparse
import contextlib
import importlib
import io
import json
from copy import deepcopy
from pathlib import Path

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

from carculator_utils.battery_supply import load_battery_supply, select_background

CASES = [
    ("carculator", "Car", "Medium", "BEV", {}),
    ("carculator_bus", "Bus", "13m-city", "BEV-depot", {}),
    ("carculator_truck", "Truck", "40t", "BEV", {"cycle": "Regional delivery"}),
    ("carculator_two_wheeler", "TwoWheeler", "Motorcycle 11-35kW", "BEV", {}),
]


def unit_battery_scores(inventory):
    """Score a kg of each chemistry while holding the origin electricity fixed."""
    metadata, arrays = load_battery_supply()
    category = list(inventory.impact_categories).index("climate change")
    output = []
    for i, year in enumerate(inventory.scope["year"]):
        B = inventory.B.isel(year=0).values
        matrix = inventory.A[0, :, :, i]
        if inventory.battery_supply_rows:
            columns = list(inventory.battery_electricity_columns.values())
            demand = np.zeros((matrix.shape[0], 3))
            demand[columns, np.arange(3)] = 1
            grid_scores = B[category] @ splu(sparse.csc_matrix(matrix)).solve(demand)
            electricity = select_background(
                metadata, arrays["electricity"], "static", year
            )
            residual = select_background(
                metadata, arrays["scores_ef_midpoint"], "static", year
            )
            scores = residual[category] + grid_scores @ electricity
        else:
            columns = [inventory.inputs[tuple(label)] for label in metadata["markets"]]
            demand = np.zeros((matrix.shape[0], len(columns)))
            demand[columns, np.arange(len(columns))] = 1
            scores = B[category] @ splu(sparse.csc_matrix(matrix)).solve(demand)
        output.extend(
            {
                "chemistry": chemistry,
                "year": year,
                "kg_co2e_per_kg_battery": float(score),
            }
            for chemistry, score in zip(metadata["chemistries"], scores)
        )
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    metadata, _ = load_battery_supply()
    report = {
        "background_scenario": "static",
        "method": "EF v3.1 climate change, GWP100",
        "country_of_use": "CH",
        "vehicle_unit": "kg CO2-eq per vehicle kilometre",
        "battery_unit": "kg CO2-eq per kg traded battery",
        "resource_sha256": metadata["resource_sha256"],
        "vehicles": [],
        "unit_batteries": [],
        "source_parity": metadata["backgrounds"],
    }
    for name, prefix, size, powertrain, kwargs in CASES:
        package = importlib.import_module(name)
        inputs = getattr(package, prefix + "InputParameters")()
        inputs.static()
        _, array = package.fill_xarray_from_input_parameters(
            inputs,
            scope={
                "size": [size],
                "powertrain": [powertrain],
                "year": [2025, 2030],
            },
        )
        with contextlib.redirect_stdout(io.StringIO()):
            model = getattr(package, prefix + "Model")(array, country="CH", **kwargs)
            model.set_all()
        for origin in ("source", "CN", "FR"):
            selected = deepcopy(model)
            selected.energy_storage["origin"] = origin
            with contextlib.redirect_stdout(io.StringIO()):
                inventory = getattr(package, "Inventory" + prefix)(
                    selected, scenario="static", method="ef"
                )
                results = inventory.calculate_impacts()
            for year in (2025, 2030):
                report["vehicles"].append(
                    {
                        "package": name,
                        "size": size,
                        "powertrain": powertrain,
                        "year": year,
                        "origin": origin,
                        "kg_co2e_per_vkm": float(
                            results.sel(
                                year=year, impact_category="climate change"
                            ).sum()
                        ),
                        "battery_kg_co2e_per_vkm": float(
                            results.sel(
                                year=year,
                                impact_category="climate change",
                                impact="energy storage",
                            ).sum()
                        ),
                    }
                )
            if name == "carculator":
                report["unit_batteries"].extend(
                    dict(row, origin=origin) for row in unit_battery_scores(inventory)
                )
            print(f"Recorded {name}, {origin}", flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
