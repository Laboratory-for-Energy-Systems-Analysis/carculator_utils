"""Completed vehicle inventories retain aggregate results when time is frozen."""

import importlib

import numpy as np
import pytest
import xarray as xr

from carculator_utils import TemporalPolicy

DOWNSTREAM_CASES = [
    (
        "carculator_truck",
        "Truck",
        "40t",
        "BEV",
        {"cycle": "Regional delivery"},
    ),
    (
        "carculator_truck",
        "Truck",
        "40t",
        "FCEV",
        {"cycle": "Regional delivery"},
    ),
    ("carculator_bus", "Bus", "13m-city", "BEV-depot", {}),
    ("carculator_bus", "Bus", "13m-city", "FCEV", {}),
    (
        "carculator_two_wheeler",
        "TwoWheeler",
        "Motorcycle 11-35kW",
        "BEV",
        {},
    ),
]


def frozen_temporal_mix(inventory, schedule, value, combined_dim, year):
    if inventory.battery_supply_rows:
        battery = inventory.battery_electricity_mix.sel(calendar_year=year).values
        inventory.background_configuration[
            "temporal custom battery electricity mix"
        ] = xr.DataArray(
            np.broadcast_to(
                battery, (schedule.sizes["calendar_year"], len(battery))
            ).copy(),
            dims=("calendar_year", "technology"),
            coords={
                "calendar_year": schedule.calendar_year,
                "technology": inventory.battery_electricity_technologies,
            },
        )
    mix = inventory.electricity_mix.sel(
        value=value, combined_dim=combined_dim, year=year
    ).values
    return xr.DataArray(
        np.broadcast_to(mix, (schedule.sizes["calendar_year"], len(mix))).copy(),
        dims=("calendar_year", "technology"),
        coords={
            "calendar_year": schedule.calendar_year,
            "technology": inventory.electricity_technologies,
        },
    )


@pytest.mark.family
@pytest.mark.parametrize("powertrain", ["BEV", "ICEV-p", "FCEV", "PHEV-p"])
def test_car_temporal_impacts_collapse_to_static_aggregate(powertrain):
    car = pytest.importorskip("carculator")
    inputs = car.CarInputParameters()
    inputs.static()
    _, array = car.fill_xarray_from_input_parameters(
        inputs,
        scope={
            "size": ["Medium"],
            "powertrain": [powertrain],
            "year": [2025],
        },
    )
    source = array.copy(deep=True)
    model = car.CarModel(array)
    model.set_all()
    inventory = car.InventoryCar(model, scenario="static")
    before = inventory.A.copy()
    schedule = inventory.lifecycle_schedule()

    # Freeze the operating electricity mix to isolate and prove lifecycle-event
    # conservation. Dynamic annual mixes are intentionally allowed to change the
    # result and are covered analytically by the annual-mix tests.
    inventory.background_configuration["temporal custom electricity mix"] = (
        frozen_temporal_mix(
            inventory,
            schedule,
            array.value.values[0],
            f"Medium - {powertrain}",
            2025,
        )
    )
    ordinary = inventory.calculate_impacts().sum("impact")
    temporal = inventory.calculate_temporal_impacts(
        normalization="functional_unit"
    ).sum(("calendar_year", "lifecycle_stage", "impact"))

    xr.testing.assert_allclose(temporal, ordinary, rtol=5e-7, atol=1e-10)
    np.testing.assert_array_equal(inventory.A, before)
    xr.testing.assert_identical(array, source)


@pytest.mark.family
def test_car_temporal_output_retains_cohort_and_calendar_years():
    car = pytest.importorskip("carculator")
    inputs = car.CarInputParameters()
    inputs.static()
    _, array = car.fill_xarray_from_input_parameters(
        inputs,
        scope={"size": ["Medium"], "powertrain": ["BEV"], "year": [2025]},
    )
    model = car.CarModel(array)
    model.set_all()
    inventory = car.InventoryCar(model, scenario="static")
    result = inventory.calculate_temporal_impacts()

    assert result.year.values.tolist() == [2025]
    assert result.calendar_year.min().item() == 2023
    assert result.calendar_year.max().item() == 2042
    assert result.attrs["year_meaning"].startswith("vehicle cohort")
    assert result.attrs["normalization"] == "vehicle"
    assert set(result.lifecycle_stage.values) == {
        "manufacturing",
        "use",
        "maintenance",
        "replacement",
        "end of life",
    }
    coverage = inventory.temporal_coverage()
    assert coverage["vehicle_family"] == "car"
    assert coverage["cohort_years"] == [2025]
    assert coverage["calendar_years"] == [2023, 2042]
    assert sum(coverage["stage_event_counts"].values()) == coverage["event_count"]
    assert coverage["direct_exchange_coverage"].startswith("all non-structural")
    assert coverage["resolved_maintenance_interval_years"] == {"Medium - BEV": [2.0]}


@pytest.mark.family
def test_discrete_service_policy_conserves_car_aggregate_impacts():
    car = pytest.importorskip("carculator")
    inputs = car.CarInputParameters()
    inputs.static()
    _, array = car.fill_xarray_from_input_parameters(
        inputs,
        scope={"size": ["Medium"], "powertrain": ["BEV"], "year": [2025]},
    )
    model = car.CarModel(array)
    model.set_all()
    inventory = car.InventoryCar(model, scenario="static")
    policy = TemporalPolicy(service_intervals={"maintenance": 40_000})
    schedule = inventory.lifecycle_schedule(policy)
    inventory.background_configuration["temporal custom electricity mix"] = (
        frozen_temporal_mix(
            inventory,
            schedule,
            array.value.values[0],
            "Medium - BEV",
            2025,
        )
    )

    ordinary = inventory.calculate_impacts().sum("impact")
    temporal = inventory.calculate_temporal_impacts(
        policy, normalization="functional_unit"
    ).sum(("calendar_year", "lifecycle_stage", "impact"))

    xr.testing.assert_allclose(temporal, ordinary, rtol=5e-7, atol=1e-10)
    assert schedule.service_event.sel(service_component="maintenance").sum() > 0


@pytest.mark.family
@pytest.mark.parametrize(
    "package,prefix,size,powertrain,model_options",
    DOWNSTREAM_CASES,
    ids=[case[0] for case in DOWNSTREAM_CASES],
)
def test_downstream_family_temporal_conservation(
    package, prefix, size, powertrain, model_options
):
    module = pytest.importorskip(package)
    inputs = getattr(module, prefix + "InputParameters")()
    inputs.static()
    _, array = module.fill_xarray_from_input_parameters(
        inputs,
        scope={"size": [size], "powertrain": [powertrain], "year": [2025]},
    )
    model = getattr(module, prefix + "Model")(array, **model_options)
    model.set_all()
    inventory = getattr(module, "Inventory" + prefix)(model, scenario="static")
    schedule = inventory.lifecycle_schedule()
    inventory.background_configuration["temporal custom electricity mix"] = (
        frozen_temporal_mix(
            inventory,
            schedule,
            array.value.values[0],
            f"{size} - {powertrain}",
            2025,
        )
    )
    ordinary = inventory.calculate_impacts().sum("impact")
    temporal = inventory.calculate_temporal_impacts(
        normalization="functional_unit"
    ).sum(("calendar_year", "lifecycle_stage", "impact"))

    xr.testing.assert_allclose(temporal, ordinary, rtol=5e-7, atol=1e-10)
    assert inventory.lifecycle_events.events
    if inventory.vm.vehicle_type in {"truck", "bus"}:
        maintenance = [
            event
            for event in inventory.lifecycle_events.events
            if event.source_group == "maintenance"
        ]
        assert maintenance
        assert {event.stage for event in maintenance} == {"maintenance"}
