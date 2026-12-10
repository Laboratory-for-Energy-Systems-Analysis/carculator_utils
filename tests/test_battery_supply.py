"""Battery-origin electricity retains the rest of the inventory and source mode."""

import csv
import importlib.util
import io
import json
import zipfile
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

import numpy as np
import pytest
import xarray as xr
from scipy import sparse
from scipy.sparse.linalg import spsolve

from carculator_utils.battery_supply import (
    battery_export_exchanges,
    load_battery_supply,
    select_background,
    set_battery_year,
    zero_characterized_battery_indicators,
)


def test_decomposition_preserves_cycles_signed_exchanges_and_nonunit_production():
    path = Path(__file__).parents[1] / "dev/battery_matrix_tools.py"
    if not path.exists():
        pytest.skip("Source-only compiler helpers")
    spec = importlib.util.spec_from_file_location("battery_matrix_tools", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # battery, material, grid electricity, special electricity; electricity
    # generation also consumes material and must retain that full lifecycle.
    matrix = np.eye(4)
    matrix[0, 0] = 2
    matrix[1, 0], matrix[2, 0] = -3, -4
    matrix[0, 1], matrix[3, 1] = -0.1, -2
    matrix[1, 2], matrix[2, 3] = -0.05, -0.2
    matrix[1, 3] = 0.1  # signed substitution
    biosphere = sparse.csr_matrix([[1, 2, 5, 7], [0, -3, 0, 0]])
    demand = np.array([[1, 2], [0, 0], [0, 0], [0, 0]])
    residual, quantities, original = module.decompose_electricity(
        sparse.csc_matrix(matrix), biosphere, demand, {2, 3}, {2, 3}, {2}
    )
    restored = residual + biosphere @ spsolve(
        sparse.csc_matrix(matrix), np.eye(4)[:, [2]] @ quantities[[2]]
    )
    np.testing.assert_allclose(restored, original)
    np.testing.assert_allclose(original[:, 1], 2 * original[:, 0])
    assert quantities[2, 0] > 0
    assert residual[1, 0] < 0  # uptake/substitution signs survive


def test_background_selection_uses_historical_npi_and_explicit_horizon():
    metadata = {
        "backgrounds": [
            {"scenario": "static", "year": 2020},
            {"scenario": "SSP2-NPi", "year": 2005},
            {"scenario": "SSP2-NPi", "year": 2020},
            {"scenario": "SSP2-NPi", "year": 2030},
            {"scenario": "SSP2-PkBudg650", "year": 2030},
        ]
    }
    values = np.array([99, 5, 20, 30, 10.0])
    assert select_background(metadata, values, "static", 2050) == 99
    assert select_background(metadata, values, "SSP2-PkBudg650", 2025) == 15
    assert select_background(metadata, values, "SSP2-PkBudg650", 1900) == 5
    with pytest.raises(ValueError, match="exceeds"):
        select_background(metadata, values, "SSP2-PkBudg650", 1900, "error")


def test_complete_resource_has_exact_residual_characterization():
    metadata, arrays = load_battery_supply()
    assert len(metadata["chemistries"]) == 11
    assert len(metadata["backgrounds"]) == 13
    assert set(metadata["replaced_products"].values()) == {"HV", "MV", "LV"}
    for group in metadata["categories"]:
        expected = np.einsum(
            "cf,bfk->bck", arrays["cf_" + group], arrays["residual_inventory"]
        )
        np.testing.assert_allclose(
            expected, arrays["scores_" + group], rtol=1e-11, atol=1e-12
        )
    assert not arrays["electricity"].flags.writeable


@pytest.mark.parametrize("characterized", [False, True])
def test_simapro_indicator_metadata_requires_zero_factors(monkeypatch, characterized):
    import carculator_utils.battery_supply as module

    metadata = {
        "flows": [
            ["Hazardous waste disposed", ["inventory indicator", "waste"], "kilogram"]
        ],
        "categories": {"ef_midpoint": ["example"]},
    }
    values = {"cf_ef_midpoint": np.array([[float(characterized)]])}
    monkeypatch.setattr(module, "load_battery_supply", lambda: (metadata, values))
    if characterized:
        with pytest.raises(ValueError, match="reviewed SimaPro mapping"):
            zero_characterized_battery_indicators()
    else:
        assert (
            "Hazardous waste disposed",
            ("inventory indicator", "waste"),
            "kilogram",
        ) in zero_characterized_battery_indicators()


def test_resource_rejects_corruption_and_mixed_iam_bundle(tmp_path, monkeypatch):
    import shutil

    import carculator_utils.battery_supply as module

    original = module.DATA_DIR
    folder = tmp_path / "battery_supply"
    folder.mkdir()
    shutil.copyfile(original / "battery_supply/metadata.json", folder / "metadata.json")
    (folder / "inventories.npz").write_bytes(b"corrupted inventory")
    monkeypatch.setattr(module, "DATA_DIR", tmp_path)
    with pytest.raises(ValueError, match="checksum mismatch"):
        module.load_battery_supply.__wrapped__()
    shutil.copyfile(
        original / "battery_supply/inventories.npz", folder / "inventories.npz"
    )
    (tmp_path / "IAM").mkdir()
    for name in ("A_matrix.npz", "dict_inputs_A_matrix.csv", "build_manifest.json"):
        shutil.copyfile(original / "IAM" / name, tmp_path / "IAM" / name)
    (tmp_path / "IAM/dict_inputs_A_matrix.csv").write_text("wrong index\n")
    with pytest.raises(ValueError, match="resources differ: dict_inputs_A_matrix.csv"):
        module.load_battery_supply.__wrapped__()


@pytest.fixture(scope="module")
def car_model():
    car = pytest.importorskip("carculator")
    parameters = car.CarInputParameters()
    parameters.static()
    _, array = car.fill_xarray_from_input_parameters(
        parameters,
        scope={
            "size": ["Medium"],
            "powertrain": ["BEV"],
            "year": [2025, 2030],
        },
    )
    model = car.CarModel(array)
    model.set_all()
    return model, car.InventoryCar


@pytest.mark.family
@pytest.mark.parametrize(
    "chemistry",
    [
        "NMC-111",
        "NMC-532",
        "NMC-622",
        "NMC-811",
        "NMC-955",
        "LFP",
        "NCA",
        "LTO",
        "Li-O2",
        "Li-S",
        "SiB",
    ],
)
def test_origin_changes_only_battery_impacts_for_every_chemistry(car_model, chemistry):
    model, cls = car_model
    outcomes = []
    for origin in ("CN", "FR", "source"):
        selected = deepcopy(model)
        selected.energy_storage["origin"] = origin
        # Hold the physical pack constant to isolate supply-electricity effects.
        selected.energy_storage["electric"] = {
            key: chemistry for key in selected.energy_storage["electric"]
        }
        inventory = cls(selected, scenario="static", method="ef")
        impacts = inventory.calculate_impacts()
        assert np.isfinite(impacts).all()
        assert inventory.vm.country == model.country
        outcomes.append((inventory, impacts))
        xr.testing.assert_identical(selected.array, model.array)
    first, second, source = outcomes
    assert (
        float(
            abs(
                first[1].sel(impact="energy storage")
                - second[1].sel(impact="energy storage")
            ).max()
        )
        > 1e-7
    )
    other = [x for x in first[1].impact.values if x != "energy storage"]
    xr.testing.assert_allclose(
        first[1].sel(impact=other), second[1].sel(impact=other), rtol=1e-10, atol=1e-12
    )
    assert not source[0].battery_supply_rows
    assert not any("[battery electricity:" in key[0] for key in source[0].inputs)


@pytest.mark.family
@pytest.mark.parametrize("origin", [None, 42, "", "NO_SUCH_COUNTRY"])
def test_invalid_origin_fails_explicitly(car_model, origin):
    model, cls = car_model
    selected = deepcopy(model)
    selected.energy_storage["origin"] = origin
    with pytest.raises(ValueError, match="origin|electricity history"):
        cls(selected)


@pytest.mark.family
def test_event_year_updates_battery_mix_on_private_matrix(car_model):
    model, cls = car_model
    selected = deepcopy(model)
    selected.energy_storage["origin"] = "FR"
    inventory = cls(selected)
    canonical = inventory.A.copy()
    early, late = canonical[0, :, :, 0].copy(), canonical[0, :, :, 0].copy()
    set_battery_year(inventory, early, 2020)
    set_battery_year(inventory, late, 2050)
    columns = list(inventory.battery_electricity_columns.values())
    assert not np.array_equal(early[:, columns], late[:, columns])
    np.testing.assert_array_equal(inventory.A, canonical)
    with pytest.raises(ValueError, match="Battery background year"):
        set_battery_year(inventory, early, 2100, background_horizon="error")


@pytest.mark.family
def test_battery_mapping_is_independent_and_reassembly_is_idempotent(car_model):
    model, cls = car_model
    inventory = cls(model, scenario="static")
    assert not inventory.electricity_supply_originals
    assert inventory.battery_supply_originals
    metadata, _ = load_battery_supply()
    columns = [
        i for i, key in inventory.rev_inputs.items() if key[0].startswith("car, ")
    ]
    for row, chemistry in inventory.battery_supply_rows.items():
        name = metadata["markets"][chemistry][0]
        assert inventory.get_vehicle_supply_indices(name, columns) == [row] * len(
            columns
        )
    before = inventory.A.copy()
    inventory.add_battery()
    np.testing.assert_array_equal(inventory.A, before)


@pytest.mark.family
def test_origin_rewires_previously_scoped_battery_purchases(car_model):
    import carculator_utils.battery_supply as module

    model, cls = car_model
    selected = deepcopy(model)
    selected.energy_storage["origin"] = "source"
    inventory = cls(selected, scenario="static")
    metadata, _ = load_battery_supply()
    chemistry = metadata["chemistries"].index("NMC-811")
    base = inventory.inputs[tuple(metadata["markets"][chemistry])]
    key = inventory.rev_inputs[base]
    scoped = (key[0] + " [for Medium - BEV]", *key[1:])
    module._append_activities(inventory, [scoped])
    row = inventory.inputs[scoped]
    column = inventory.inputs[("car, BEV, Medium", model.country, "unit", "car")]
    purchased = inventory.A[:, base, column, :].copy()
    inventory.A[:, row, column, :] = purchased
    inventory.A[:, base, column, :] = 0
    inventory.electricity_supply_originals[row] = base
    inventory.electricity_supply_indices[column] = {base: row}
    selected.energy_storage["origin"] = "CN"
    module.specialize_battery_supplies(inventory)
    (replacement,) = inventory.get_vehicle_supply_indices(key[0], [column])
    np.testing.assert_array_equal(inventory.A[:, replacement, column, :], purchased)
    np.testing.assert_array_equal(inventory.A[:, row, column, :], 0)
    assert inventory.electricity_supply_indices[column] == {base: row}


@pytest.mark.family
def test_export_residuals_equal_runtime_scores(car_model):
    model, cls = car_model
    inventory = cls(model, method="ef", scenario="SSP2-NPi")
    metadata, arrays = load_battery_supply()
    flow_index = {(f[0], tuple(f[1]), f[2]): i for i, f in enumerate(metadata["flows"])}
    for year in inventory.scope["year"]:
        exported = battery_export_exchanges(inventory, year)
        for row in inventory.battery_supply_rows:
            exchanges = exported[inventory.rev_inputs[row][0]]
            assert exchanges
            values = np.zeros(len(flow_index))
            for exc in exchanges:
                values[
                    flow_index[(exc["name"], exc["categories"], exc["unit"])]
                ] += exc["amount"]
            expected = arrays["cf_ef_midpoint"] @ values
            observed = inventory.B.interp(year=year).values[:, row]
            np.testing.assert_allclose(expected, observed, rtol=1e-10, atol=1e-12)


@pytest.mark.family
@pytest.mark.export
@pytest.mark.parametrize("software", ["brightway2", "simapro", "openlca"])
def test_origin_exports_retain_residual_carbon_in_every_format(
    car_model, software, tmp_path
):
    from brightpath import BrightwayInventory

    model, cls = car_model
    inventory = cls(model, scenario="static", method="ef")
    original = inventory.A.copy()
    with pytest.warns(UserWarning) if software == "openlca" else nullcontext():
        contents = inventory.export_lci(
            software=software, format="string", ecoinvent_version="3.12"
        )
    assert len(contents) == 2
    for year, content in zip(inventory.scope["year"], contents):
        chemistry = inventory.vm.energy_storage["electric"][("BEV", "Medium", year)]
        metadata, _ = load_battery_supply()
        row = next(
            row
            for row, index in inventory.battery_supply_rows.items()
            if metadata["chemistries"][index] == chemistry
        )
        name = inventory.rev_inputs[row][0]
        expected = sum(
            e["amount"]
            for e in battery_export_exchanges(inventory, year)[name]
            if e["name"] == "Carbon dioxide, fossil" and e["categories"][0] == "air"
        )
        if software == "brightway2":
            path = tmp_path / f"battery-{year}.xlsx"
            path.write_bytes(content)
            loaded = BrightwayInventory.from_excel(path).data
            battery = next(a for a in loaded if a["name"] == name)
            observed = sum(
                e["amount"]
                for e in battery["exchanges"]
                if e["type"] == "biosphere"
                and e["name"] == "Carbon dioxide, fossil"
                and e["categories"][0] == "air"
            )
        elif software == "openlca":
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                battery = next(
                    json.loads(archive.read(p))
                    for p in archive.namelist()
                    if p.startswith("processes/")
                    and json.loads(archive.read(p))["name"] == name
                )
            observed = sum(
                e["amount"]
                for e in battery["exchanges"]
                if e["flow"]["name"] == "Carbon dioxide, fossil" and not e["isInput"]
            )
        else:
            block, active = [], False
            blocks = []
            for line in csv.reader(io.StringIO(content), delimiter=";"):
                if line == ["Process"]:
                    if block:
                        blocks.append(block)
                    block = []
                block.append(line)
            blocks.append(block)

            def has_product(block):
                section = False
                for line in block:
                    if line == ["Products"]:
                        section = True
                    elif not line or len(line) == 1:
                        section = False
                    elif section and name.lower() in line[0].lower():
                        return True
                return False

            block = next(b for b in blocks if has_product(b))
            assert "Battery inventory indicators retained as metadata" in content
            observed = 0
            for line in block:
                if line == ["Emissions to air"]:
                    active = True
                elif not line or (len(line) == 1):
                    active = False
                elif active and line[0] == "Carbon dioxide, fossil":
                    observed += float(line[3])
        assert observed == pytest.approx(expected, rel=1e-9, abs=1e-10)
    np.testing.assert_array_equal(inventory.A, original)


@pytest.mark.family
def test_tyndp_battery_hydrogen_supply_is_independent_of_custom_operation(car_model):
    model, cls = car_model
    selected = deepcopy(model)
    selected.energy_storage["origin"] = "FR"
    # Operational custom mixes use the original 21 generators. The battery must
    # still expose TYNDP's hydrogen generators and its own electrolysis supply.
    custom = np.zeros((2, 21))
    custom[:, 1] = 1
    inventory = cls(
        selected,
        background_configuration={
            "electricity scenario": "tyndp-2026-ntplus",
            "custom electricity mix": custom,
        },
    )
    assert inventory.battery_hydrogen_activities
    assert len(inventory.battery_electricity_technologies) > 21
    pem = next(
        inventory.inputs[key]
        for key in inventory.battery_hydrogen_activities
        if key[0].startswith("hydrogen supply for electricity, PEM")
    )
    lv = inventory.battery_electricity_columns["LV"]
    assert np.all(inventory.A[:, lv, pem, :] < 0)
    prep = inventory.inputs[
        (
            "electricity supply for fuel preparation",
            model.country,
            "kilowatt hour",
            "electricity, low voltage",
        )
    ]
    np.testing.assert_array_equal(inventory.A[:, prep, pem, :], 0)
    assert np.isfinite(inventory.calculate_impacts()).all()


@pytest.mark.family
@pytest.mark.parametrize(
    "package,prefix,size,powertrains,kwargs",
    [
        ("carculator", "Car", "Medium", ["BEV", "PHEV-p", "FCEV"], {}),
        ("carculator_bus", "Bus", "13m-city", ["BEV-depot", "FCEV"], {}),
        (
            "carculator_truck",
            "Truck",
            "40t",
            ["BEV", "PHEV-d", "FCEV"],
            {"cycle": "Regional delivery"},
        ),
        ("carculator_two_wheeler", "TwoWheeler", "Motorcycle 11-35kW", ["BEV"], {}),
    ],
)
def test_family_origin_respects_year_and_sample_mass(
    package, prefix, size, powertrains, kwargs
):
    import importlib

    module = pytest.importorskip(package)
    parameters = getattr(module, prefix + "InputParameters")()
    parameters.static()
    _, array = module.fill_xarray_from_input_parameters(
        parameters,
        scope={
            "size": [size],
            "powertrain": powertrains,
            "year": [2025, 2030],
        },
    )
    array = array.isel(value=[0, 0]).assign_coords(value=["reference", "long-life"])
    array.loc[dict(parameter="lifetime kilometers", value="long-life")] *= 1.5
    model = getattr(module, prefix + "Model")(array, country="CH", **kwargs)
    model.set_all()
    inventories = []
    for origin in ("CN", "FR"):
        selected = deepcopy(model)
        selected.energy_storage["origin"] = origin
        inventory = getattr(module, "Inventory" + prefix)(
            selected, scenario="SSP2-PkBudg650"
        )
        assert np.isfinite(inventory.calculate_impacts()).all()
        columns = [
            i
            for i, key in inventory.rev_inputs.items()
            if key[0].startswith(model.vehicle_type + ", ")
        ]
        purchased = -inventory.A[:, list(inventory.battery_supply_rows)][
            :, :, columns
        ].sum(axis=1)
        expected = (
            (
                inventory.array.sel(parameter="energy battery mass")
                * (1 + inventory.array.sel(parameter="battery lifetime replacements"))
            )
            .transpose("value", "combined_dim", "year")
            .values
        )
        np.testing.assert_allclose(purchased, expected, rtol=2e-6, atol=1e-9)
        xr.testing.assert_identical(selected.array, model.array)
        inventories.append(inventory)
    assert not np.array_equal(
        inventories[0].calculate_impacts(), inventories[1].calculate_impacts()
    )
