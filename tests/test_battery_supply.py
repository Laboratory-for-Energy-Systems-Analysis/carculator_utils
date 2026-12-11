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
    STAGE_MIX,
    TEMPORAL_STAGE_MIX,
    battery_calendar_mixes,
    battery_export_exchanges,
    load_battery_stage_source,
    load_battery_stages,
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

    residual, _, original, removed, supply, solve_inventory = (
        module.decompose_electricity(
            sparse.csc_matrix(matrix),
            biosphere,
            demand,
            {2, 3},
            {2, 3},
            {2},
            return_boundary=True,
        )
    )
    by_stage = module.stage_electricity(
        removed, supply, {2: "MV"}, ("manufacturing", "extraction", "other", "other")
    )
    # Material throughput is 3 times battery throughput, so the signed
    # feedback leaves a net production coefficient of 2 - 0.1 * 3.
    np.testing.assert_allclose(by_stage[2, 1], np.array([4, 8]) / 1.7)
    np.testing.assert_allclose(by_stage.sum(axis=0)[1], quantities[2])
    source_inventory = module.stage_source_inventory(
        removed,
        supply,
        {2: "MV"},
        ("manufacturing", "extraction", "other", "other"),
        solve_inventory,
    )
    np.testing.assert_allclose(residual + source_inventory.sum(axis=0), original)
    np.testing.assert_array_equal(source_inventory[0], 0)
    assert module.battery_stage(("cobalt production", "GLO", "kg", "cobalt")) == "mixed"
    assert (
        module.battery_stage(("spodumene production", "AU", "kg", "spodumene"))
        == "extraction"
    )
    assert (
        module.battery_stage(("battery cell production, LFP", "CN", "kg", "cell"))
        == "manufacturing"
    )
    assert (
        module.battery_stage(
            ("NMC811 oxide production, for Li-ion battery", "CN", "kg", "oxide")
        )
        == "manufacturing"
    )
    assert (
        module.battery_stage(
            ("lithium carbonate production, from spodumene", "CN", "kg", "carbonate")
        )
        == "refining"
    )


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


def test_static_stage_bundle_reconciles_and_keeps_integrated_cobalt_separate():
    metadata, arrays = load_battery_supply()
    staged, quantities = load_battery_stages()
    i = metadata["chemistries"].index("NMC-811")
    totals = quantities[0, :, :, i].sum(axis=-1)
    np.testing.assert_allclose(quantities[0].sum(axis=0), arrays["electricity"][0])
    assert totals[staged["stages"].index("mixed")] > 18.76
    assert totals[staged["stages"].index("extraction")] == pytest.approx(1.02, abs=0.01)
    assert totals[staged["stages"].index("manufacturing")] > 2.19
    assert not quantities.flags.writeable


def test_source_electricity_by_stage_reconstructs_the_original_scores():
    metadata, arrays = load_battery_supply()
    stages, _ = load_battery_stages()
    database_index = {
        row["database"]: i for i, row in enumerate(metadata["backgrounds"])
    }
    indices = [database_index[row["database"]] for row in stages["backgrounds"]]
    assert indices == list(range(len(metadata["backgrounds"])))
    original = arrays["residual_inventory"][indices] + load_battery_stage_source().sum(
        axis=1
    )
    for group in metadata["categories"]:
        np.testing.assert_allclose(
            arrays["cf_" + group] @ original,
            arrays["source_scores_" + group][indices],
            rtol=5e-6,
            atol=1e-11,
        )


def test_stage_coverage_rejects_missing_years_without_filling_from_static():
    from carculator_utils.battery_supply import _check_stage_coverage

    metadata, _ = load_battery_supply()
    records = metadata["backgrounds"]
    incomplete = {"backgrounds": [r for r in records if r["year"] != 2030]}
    _check_stage_coverage(metadata, incomplete, "static")
    with pytest.raises(ValueError, match="unavailable for scenario"):
        _check_stage_coverage(metadata, incomplete, "SSP2-PkBudg650")
    _check_stage_coverage(metadata, metadata, "SSP2-PkBudg650")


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
    model = car.CarModel(array, energy_storage={"origin": "CN"})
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


@pytest.mark.family
def test_stage_grids_isolate_delivered_demands_and_keep_other_source_grids(car_model):
    model, cls = car_model
    selected = deepcopy(model)
    selected.energy_storage["origin"] = "source"
    first = cls(selected, scenario="static")
    baseline = first.calculate_impacts()
    changed = cls(
        selected,
        scenario="static",
        background_configuration={STAGE_MIX: {"extraction": "FR"}},
    )
    metadata, arrays = load_battery_supply()
    staged, quantities = load_battery_stages()
    assert set(changed.battery_grids) == {"extraction"}
    stage_index = staged["stages"].index("extraction")
    extract = quantities[0, stage_index]
    stage_source = load_battery_stage_source()[0]
    residual = arrays["residual_inventory"][0] + np.delete(
        stage_source, stage_index, axis=0
    ).sum(axis=0)
    # Omissions are preserved as the full original supplier LCI, not an
    # approximation reconstructed from the default country's generation shares.
    group = f"{changed.method}_{changed.indicator}"
    residual_scores = arrays["cf_" + group] @ residual
    for row, chemistry in changed.battery_supply_rows.items():
        markets = list(changed.battery_grids["extraction"]["columns"].values())
        expected = np.broadcast_to(extract[:, chemistry, None], (3, 2))
        np.testing.assert_allclose(-changed.A[0, markets, row, :], expected)
        np.testing.assert_allclose(
            changed.B.values[:, :, row],
            np.broadcast_to(residual_scores[:, chemistry], changed.B.shape[:2]),
        )
    outcome = changed.calculate_impacts()
    assert (
        float(
            abs(
                outcome.sel(impact="energy storage")
                - baseline.sel(impact="energy storage")
            ).max()
        )
        > 1e-8
    )
    other = [v for v in baseline.impact.values if v != "energy storage"]
    xr.testing.assert_allclose(outcome.sel(impact=other), baseline.sel(impact=other))


@pytest.mark.family
def test_default_model_preserves_original_battery_grid(car_model):
    model, cls = car_model
    default = type(model)(model.array.copy(deep=True))
    assert default.energy_storage["origin"] == "source"
    default.set_all()
    inventory = cls(default, scenario="static")
    assert not inventory.battery_supply_rows
    assert not getattr(inventory, "battery_grids", {})


@pytest.mark.family
@pytest.mark.parametrize("scenario", ["SSP2-NPi", "SSP2-PkBudg1000", "SSP2-PkBudg650"])
def test_prospective_stage_quantities_are_interpolated_for_each_year(
    car_model, scenario
):
    staged, demand = load_battery_stages()
    model, cls = car_model
    inventory = cls(
        model,
        scenario=scenario,
        background_configuration={STAGE_MIX: {"refining": "FR"}},
    )
    refining = demand[:, staged["stages"].index("refining")]
    earlier = next(
        i
        for i, background in enumerate(staged["backgrounds"])
        if (background["scenario"], background["year"]) == ("SSP2-NPi", 2020)
    )
    later = next(
        i
        for i, background in enumerate(staged["backgrounds"])
        if (background["scenario"], background["year"]) == (scenario, 2030)
    )
    columns = list(inventory.battery_grids["refining"]["columns"].values())
    for row, chemistry in inventory.battery_supply_rows.items():
        np.testing.assert_allclose(
            -inventory.A[0, columns, row, 0],
            (refining[earlier, :, chemistry] + refining[later, :, chemistry]) / 2,
        )
        np.testing.assert_allclose(
            -inventory.A[0, columns, row, 1], refining[later, :, chemistry]
        )
    assert np.isfinite(inventory.calculate_impacts()).all()


@pytest.mark.family
@pytest.mark.parametrize(
    "configuration,scenario,origin,error",
    [
        ({STAGE_MIX: {"transport": "CN"}}, "static", "CN", "must map battery stages"),
        ({STAGE_MIX: {"refining": "NO_SUCH_COUNTRY"}}, "static", "CN", "origin"),
        (
            {STAGE_MIX: {"refining": "CN"}, "custom battery electricity mix": [[1]]},
            "static",
            "source",
            "either a whole-battery",
        ),
        ({TEMPORAL_STAGE_MIX: {"refining": [[1]]}}, "static", "CN", "matching stages"),
    ],
)
def test_stage_configuration_errors(car_model, configuration, scenario, origin, error):
    model, cls = car_model
    selected = deepcopy(model)
    selected.energy_storage["origin"] = origin
    with pytest.raises(ValueError, match=error):
        cls(selected, scenario=scenario, background_configuration=configuration)


@pytest.mark.family
def test_stage_custom_calendar_mix_keeps_cohort_and_event_grids_independent(car_model):
    model, cls = car_model
    first = cls(model, scenario="static")
    technologies = first.battery_electricity_technologies
    shares = xr.DataArray(
        np.eye(len(technologies))[[0, 1]],
        dims=("year", "technology"),
        coords={"year": [2025, 2030], "technology": technologies},
    ).transpose("technology", "year")
    inventory = cls(
        model,
        scenario="static",
        background_configuration={STAGE_MIX: {"refining": shares, "mixed": "FR"}},
    )
    years = inventory.lifecycle_schedule().calendar_year.values
    with pytest.raises(ValueError, match=TEMPORAL_STAGE_MIX):
        inventory.calculate_temporal_impacts()
    calendar = np.eye(len(technologies))[np.arange(len(years)) % 2]
    inventory.background_configuration[TEMPORAL_STAGE_MIX] = {"refining": calendar}
    observed = battery_calendar_mixes(inventory, years, temporal=True)
    np.testing.assert_array_equal(observed["refining"], calendar)
    # Inspect actual matrix routing as well as labelled calendar shares.
    matrix = inventory.A[0, :, :, 0].copy()
    set_battery_year(
        inventory,
        matrix,
        years[1],
        grid_mixes={
            stage: mix.isel(calendar_year=[1]) for stage, mix in observed.items()
        },
    )
    grid = inventory.battery_grids["refining"]
    generators = [inventory.inputs[grid["mapping"][t]] for t in technologies]
    np.testing.assert_allclose(
        matrix[generators, grid["columns"]["MV"]], -calendar[1] * grid["losses"]["MV"]
    )
    before = inventory.A.copy()
    assert np.isfinite(inventory.calculate_temporal_impacts()).all()
    np.testing.assert_array_equal(inventory.A, before)


@pytest.mark.family
@pytest.mark.export
def test_export_preserves_stage_electricity_quantities(car_model, tmp_path):
    from brightpath import BrightwayInventory

    model, cls = car_model
    inventory = cls(
        model,
        scenario="static",
        background_configuration={STAGE_MIX: {"extraction": "FR"}},
    )
    original = inventory.A.copy()
    contents = inventory.export_lci(
        software="brightway2", format="string", ecoinvent_version="3.12"
    )
    metadata, _ = load_battery_supply()
    stage = inventory.battery_grids["extraction"]
    for j, content in enumerate(contents):
        year = inventory.scope["year"][j]
        chemistry = model.energy_storage["electric"][("BEV", "Medium", year)]
        row = next(
            row
            for row, index in inventory.battery_supply_rows.items()
            if metadata["chemistries"][index] == chemistry
        )
        path = tmp_path / f"staged-{j}.xlsx"
        path.write_bytes(content)
        loaded = BrightwayInventory.from_excel(path).data
        battery = next(a for a in loaded if a["name"] == inventory.rev_inputs[row][0])
        expected_biosphere = battery_export_exchanges(inventory, year)[battery["name"]]
        observed_co2 = sum(
            exchange["amount"]
            for exchange in battery["exchanges"]
            if exchange["type"] == "biosphere"
            and exchange["name"] == "Carbon dioxide, fossil"
            and exchange["categories"][0] == "air"
        )
        expected_co2 = sum(
            exchange["amount"]
            for exchange in expected_biosphere
            if exchange["name"] == "Carbon dioxide, fossil"
            and exchange["categories"][0] == "air"
        )
        assert observed_co2 == pytest.approx(expected_co2, rel=1e-9, abs=1e-10)
        for market in stage["markets"]:
            delivered = sum(
                exchange["amount"]
                for exchange in battery["exchanges"]
                if exchange["type"] == "technosphere" and exchange["name"] == market[0]
            )
            assert delivered == pytest.approx(
                -original[0, inventory.inputs[market], row, j]
            )
            assert any(a["name"] == market[0] and a["location"] == "FR" for a in loaded)
    np.testing.assert_array_equal(inventory.A, original)
