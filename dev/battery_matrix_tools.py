"""Pure matrix operations for an electricity-separated battery inventory."""

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import splu


def decompose_electricity(
    technosphere,
    biosphere,
    demands,
    electricity_rows,
    electricity_columns,
    replaced_rows,
    factorize=splu,
):
    """Return residual elementary flows, electricity quantities and source LCI.

    Cut purchases at the first electricity supplier on each upstream path.
    Electricity suppliers retain their complete original upstream inventories.
    Special electricity outside ``replaced_rows`` is folded into the residual.
    Signed consumption, substitution, cycles and non-unit production are retained.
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
    original = np.asarray(biosphere @ solve(full_solver, matrix, demands))
    reconstructed = residual + biosphere @ solve(full_solver, matrix, replacement)
    for value in (residual, quantities, original, reconstructed):
        if not np.isfinite(value).all():
            raise ValueError("Nonfinite battery decomposition.")
    np.testing.assert_allclose(reconstructed, original, rtol=1e-7, atol=1e-11)
    return residual, quantities, original
