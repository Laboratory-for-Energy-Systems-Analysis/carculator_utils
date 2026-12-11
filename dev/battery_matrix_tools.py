"""Pure matrix operations for an electricity-separated battery inventory."""

import re

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu

BATTERY_STAGES = ("extraction", "refining", "manufacturing", "mixed", "other")
VOLTAGES = ("HV", "MV", "LV")


def battery_stage(label, classifications=()):
    """Classify the consuming activity, never the electricity supplier.

    Integrated operations and unclassified auxiliary suppliers stay separate.
    Explicit rules cover battery foregrounds and activities whose industry
    classification does not describe the process boundary.
    """
    name, location, _, _ = label
    name = name.lower()
    if (
        name
        in {
            "cobalt production",
            "copper production, cathode, solvent extraction and electrowinning process",
            "purified natural graphite production",
            "heavy mineral sand quarry operation and titania slag production",
        }
        or (name == "gold production" and location != "TZ")
        or re.search(
            r"mine operation (?:with refinery|and refining)|extraction and refinery",
            name,
        )
    ):
        return "mixed"
    if name.startswith("treatment"):
        return "other"
    if name == "spodumene production" or re.search(
        r"mine operation|quarry operation|^iron ore beneficiation|^phosphate rock beneficiation|^lithium brine inspissation",
        name,
    ):
        return "extraction"
    if re.search(
        r"^(?:battery (?:cell |module |pack )?(?:production|assembly)|"
        r"factory construction and operation, for lis battery|"
        r"(?:(?:cathode|anode)(?: production|,))(?!.*electrolysis)|"
        r"battery separator|separator (?:production|manufacturing)|"
        r"electrolyte(?:,| production| mixing)|(?:oxygen tank|bms) production|"
        r"(?:module|pack) packaging|cooling system production|surface production process|"
        r"film extrusion process, lithium|lithium foil production|.*busbar production|"
        r"binder production, pvdf|cleaning surface production|"
        r"nmc\d+ oxide|nca oxide|lto electrode material|nmmt active material|"
        r"hard carbon,|cnt production,|coated natural graphite production|"
        r"synthetic graphite production, battery grade|lithium iron phosphate production|"
        r"casting,|sheet rolling,|injection moulding)",
        name,
    ):
        return "manufacturing"
    if re.search(
        r"^(?:graphite block production|synthetic graphite production|"
        r"lithium (?:brine|carbonate|chloride|hydroxide|production,)|"
        r"cobalt (?:hydroxide|sulfate) production|cobalt hydroxide,|"
        r"1,2-dichloro-1,1-difluoroethane)",
        name,
    ) or any(
        term in name
        for term in (
            "cf3so2",
            "sba-15",
            "cmk-3",
            "trimethylchlorosilane",
            "dol production, for lis",
            "lino3 production",
            "(me3si)2nh",
            "pluronic p123",
        )
    ):
        return "refining"
    for scheme, code in classifications:
        if scheme.startswith("ISIC rev.4") and code[:2].isdigit():
            industry = int(code[:2])
            if 5 <= industry <= 9:
                return "extraction"
            if 10 <= industry <= 24:
                return "refining"
            if 25 <= industry <= 33:
                return "manufacturing"
            break
    return "other"


def stage_electricity(removed, supply, replaced, consumer_stages):
    """Return net delivered kWh by stage, voltage, and battery chemistry."""
    result = np.zeros((len(BATTERY_STAGES), len(VOLTAGES), supply.shape[1]))
    stages = np.asarray(consumer_stages)
    for i, stage in enumerate(BATTERY_STAGES):
        consumers = stages == stage
        for j, voltage in enumerate(VOLTAGES):
            rows = [row for row, v in replaced.items() if v == voltage]
            coefficients = -np.asarray(removed[rows].sum(axis=0)).ravel()
            result[i, j] = coefficients[consumers] @ supply[consumers]
    return result


def stage_source_inventory(removed, supply, replaced, consumer_stages, solve_inventory):
    """Reconstruct source-grid elementary flows for each purchasing stage."""
    stages = np.asarray(consumer_stages)
    replace_rows = sorted(replaced)
    isolated = removed[replace_rows].tocsr()
    rhs = np.zeros_like(supply)
    inventories = []
    for stage in BATTERY_STAGES:
        buyers = stages == stage
        rhs[replace_rows] = -isolated[:, buyers] @ supply[buyers]
        inventories.append(solve_inventory(rhs))
    return np.stack(inventories)


def decompose_electricity(
    technosphere,
    biosphere,
    demands,
    electricity_rows,
    electricity_columns,
    replaced_rows,
    factorize=splu,
    *,
    return_boundary=False,
):
    """Return residual elementary flows, electricity quantities and source LCI.

    Cut purchases at the first electricity supplier on each upstream path.
    Electricity suppliers retain their complete original upstream inventories.
    Special electricity outside ``replaced_rows`` is folded into the residual.
    Signed consumption, substitution, cycles and non-unit production are retained.
    Optionally return the removed exchanges and cut supply for attribution.
    """
    matrix = technosphere.astype(np.float64).tocsc()
    demands = np.asarray(demands, dtype=float)
    if demands.ndim != 2 or demands.shape[0] != matrix.shape[0]:
        raise ValueError("Demands must have product and battery axes.")
    entries = matrix.tocoo()
    selected = np.isin(entries.row, list(electricity_rows)) & ~np.isin(
        entries.col, list(electricity_columns)
    )
    removed = sparse.csc_matrix(
        (entries.data[selected], (entries.row[selected], entries.col[selected])),
        shape=matrix.shape,
    )
    cut_solver = factorize((matrix - removed).tocsc())
    full_solver = factorize(matrix)

    def solve(solver, operator, values):
        # UMFPACK accepts individual right-hand sides; SuperLU also accepts a
        # matrix, but a shared path keeps both build environments equivalent.
        result = np.column_stack([solver.solve(col) for col in values.T])
        for _ in range(3):
            remainder = values - operator @ result
            result += np.column_stack([solver.solve(col) for col in remainder.T])
        return result

    cut_supply = solve(cut_solver, matrix - removed, demands)
    quantities = -removed @ cut_supply
    retained = quantities.copy()
    retained[list(replaced_rows)] = 0
    residual = np.asarray(
        biosphere @ (cut_supply + solve(full_solver, matrix, retained))
    )
    replacement = quantities - retained

    def solve_inventory(product_demand):
        return np.asarray(biosphere @ solve(full_solver, matrix, product_demand))

    original = solve_inventory(demands)
    reconstructed = residual + solve_inventory(replacement)
    for value in (residual, quantities, original, reconstructed):
        if not np.isfinite(value).all():
            raise ValueError("Nonfinite battery decomposition.")
    np.testing.assert_allclose(reconstructed, original, rtol=1e-7, atol=1e-11)
    if return_boundary:
        return residual, quantities, original, removed, cut_supply, solve_inventory
    return residual, quantities, original
