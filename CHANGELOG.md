# Changelog

Notable user-facing changes to `carculator_utils`.

## [1.3.9] - Unreleased

- Add independent battery supply-chain electricity mixes for extraction and
  concentration, refining, and manufacturing (including cell and pack assembly).
  Only explicitly selected stages change. Integrated mining and refining have
  an optional `mixed` setting, with no inferred split.
- Preserve original electricity suppliers by default and for all stages omitted
  from a stage override. To reproduce the implicit 1.3.8 whole-battery China
  mix, set `energy_storage={"origin": "CN"}` without stage overrides.
- Apply stage-specific mixes in ordinary and calendar-year LCIA and in exports.
  The 13 bundled backgrounds retain voltage-specific demand and reconstruct the
  original source results in all supported EF and ReCiPe categories.
  See the [battery electricity guide](docs/battery_supply.rst).

## [1.3.8] - 2026-12-10

- Restore battery-origin electricity across the upstream battery supply chain,
  including ordinary grids and aluminium/cobalt industry electricity. The
  existing default `origin="CN"` now changes impacts; `origin="source"` preserves
  the original geographic supplies. Use manufacturing/event-year mixes,
  voltage-specific delivery, and export the remaining elementary-flow inventory.
  See the [battery electricity guide](docs/battery_supply.rst).

- Add optional calendar-year lifecycle scheduling and LCIA across car, truck,
  bus and two-wheeler inventories. Preserve cohort and event-year coordinates,
  exact annual distance, discrete component replacements, final end of life,
  annual electricity and background characterization, explicit normalization,
  and an auditable conserving event ledger. Maintenance defaults to annual
  family service frequencies converted with each vehicle's assumed annual
  mileage; passenger-car BEVs and electric scooters use two-year intervals.
  Year zero now denotes the cohort's first operating year. Vehicle assembly,
  glider suppliers and unmatched production default to year -1; separately
  exposed powertrain, battery, fuel-cell, energy-storage and charger production
  default to year -2.
  Ordinary LCIA and exports are unchanged. See the
  [calendar-year guide](docs/temporal_lca.rst).
- Apply the existing petrol/diesel engine aliases to HEV and PHEV hot-emission
  deterioration, preserving hybrid coordinates and the lifetime-average
  mileage formula. Cold starts, evaporation and electric modes are unchanged.
  This retains combustion-engine ageing as a documented proxy for hybrids.
- Size FCEV electrical supply from motor shaft power divided by motor/inverter
  efficiency, plus auxiliary DC demand. Apply stack own consumption once, retain
  complementary buffer power and complete-pack mass, and preserve traction
  power when sizing starter batteries.
- Support optional battery-terminal charging limits. Regeneration supplies DC
  auxiliaries first; only energy entering storage incurs storage losses, and
  curtailed braking receives no fuel or brake-wear credit. Truck pack-specific
  constraints are opt-in; car charging remains unconstrained without evidence.
- Preserve full physical PHEV pack capacity and its replacement count across
  driving modes, independently of electric driving share.
- Close the 2020 Premise car/truck inventory campaign. Retain the generators,
  regressions and final scientific reports; remove superseded diagnostic runs
  and one-off patch scripts. Recover original vehicle identities from hash-checked
  Premise Git history instead of disposable audit JSON. See
  [the completed campaign guide](docs/premise_vehicle_update.rst).
- Expose an optional `starts_per_day` model argument for car cold-start and
  hot-soak emissions. The general default remains 2.3; the 2020 Premise car
  regeneration explicitly uses the approved Swiss estimate of 1.8 starts/day.
  Per-event factors and annual mileage are unchanged. See the
  [cold-start audit](docs/hot_emission_audit.rst#cold-start-audit).

- Separate evaporative fuel losses from exhaust NMHC speciation. Retain the
  existing soak, diurnal and running-loss benzene factors, subtract that benzene
  once from the generic NMVOC residual, and avoid assigning exhaust-derived
  aldehydes to evaporated fuel. Hot exhaust and cold-start coefficients are
  unchanged. Regenerate saved car inventories; see
  [the emission audit](docs/hot_emission_audit.rst#evaporative-speciation).

## [1.3.7] - 2026-10-11

### Migration to ecoinvent 3.12

- Use the coordinated `carculator_utils 1.3.7` background with premise 2.5.4 and ecoinvent 3.12 cutoff. The foreground matrix, activity index and all 57 LCIA coefficient matrices were rebuilt together. Recalculate saved LCA results; results from the previous background are not directly interchangeable.
- Rename explicit battery chemistry selections and chemistry-specific custom parameter names from `NMC-523` to `NMC-532`. The new inventory uses the actual 5:3:2 Ni:Mn:Co chemistry. Existing engineering and price assumptions carry forward; this is not an alias for the former inventory.
- Inventory exports now default to ecoinvent 3.12. Match exported suppliers against the documented compatible background. Ecoinvent 3.9/3.10 remain explicit legacy targets, but suppliers without verified older links raise an error; requesting an older version does not convert the new background automatically.
- Brightpath supplies Brightway Excel, SimaPro CSV and foreground openLCA JSON-LD exports. Select one sample before export; all selected years are retained. Brightway requires background matching, and openLCA requires provider and elementary-flow mapping before calculation. SimaPro uses Latin-1 and retains unsupported noise quantities in audit comments.
- Python support remains `>=3.12,<3.13` with NumPy `>=1.26.4,<2`. Install matching family versions and rebuild saved models/arrays when applying the corrected inputs, costs or inventory accounting described below.

### Other changes

- Review the documentation against current code, explain units and assumptions
  in plain English, and add validation bar charts with sources and explicit
  limits. Correct outdated descriptions of exports, repeated runs and scientific
  accounting; preserve dated historical results as such.
- Remove import-time global warning suppression and refresh API/documentation contracts; shared sulfur-table reductions use explicit pandas axis arguments.

### LCA background refresh

- Use premise's IEA PVPS 2026 upstream PV coefficients for all impact categories and background scenarios/years. Select country production mixes or generation-weighted GLO/EU27 aggregates; retain an explicit legacy solar option. Exports require the corresponding premise PV suppliers. See [electricity scenarios](docs/electricity_scenarios.rst).
- Rebuild A, the aligned activity index and all 57 B coefficient matrices from 13 isolated premise 2.5.4 databases using ecoinvent 3.12 cutoff. Preserve signed/non-unit production, weighted migrations and custom noise factors; fail on missing or ambiguous suppliers.
- Replace NMC-523 with NMC-532 and the actual ecoinvent 5:3:2 chemistry. Existing physical/cost assumptions carry forward as documented priors.
- Add reproducible build, compilation, completed-model and destination-audit scripts with pinned dependencies, source hashes and full/reduced Brightway parity checks.
- Default exports to ecoinvent 3.12, resolve logical supplier labels and disaggregations, and reject unverified older supplier links. Refresh biological methanation to the latest source recipe's regional hydrogen market.
- Select B files by exact filenames and validate A/B shapes and finite coefficients, preventing method names in directory paths from selecting the wrong matrices.

### Compatibility and installation

- Preserve emissions and IAM text-resource fingerprints across fresh Linux/macOS and Windows checkouts. Correct eleven emissions hashes recorded from CRLF working files to match the committed LF bytes; retain all numerical values and verify both checkout modes with real Git operations.
- Add `brightpath>=1.0.0a6,<1.1` for inventory export. Its dependencies include `bw2io`, XlsxWriter and `olca-schema`; core model/LCIA calculations keep lazy imports and require no Brightway project. The `brightway` extra selects the legacy stack (`bw2io<0.9`, `bw2data<4`, `bw2calc<2`); `excel` remains a compatibility extra.

### Model and inventory changes

- Correct the HDPE- and aluminium-lined 700-bar hydrogen tank recipes to one kilogram of dry assembly, using the material totals in Evangelisti et al. (2017). Convert the source manufacturing electricity from MJ to kWh, preserve processing services separately, and retain the correction in future background builds. See [source and boundary](docs/validity.rst#hydrogen-tank-material-inventories).
- Follow actual foreground links when replacing fuel-production electricity, including expanded upstream supply chains; preserve embedded electricity in suppliers represented only by background impact coefficients. Verify supplier order and completed fuel inventories.
- Exclude aggregate hydrocarbon totals from inventories and physical carbon balances when the individual species are already counted, preventing duplicate pollutant burdens. Attribute rural exhaust to immediate non-urban air rather than a distant-air compartment.
- Correct shifted LCIA metadata fields and the reported units for ReCiPe fossil resource scarcity (kg oil-equivalent), ReCiPe ionising radiation (kBq Co-60-equivalent), and EF freshwater ecotoxicity (CTUe). Preserve category identifiers, row order and verified coefficient values. Use `indicator` for assessment level and `method` for method group; coefficient builds now reject inconsistent units. See [LCIA metadata](docs/lcia_metadata.rst).

- Add pressure-dependent hydrogen compression electricity to vehicle fuel supply. Blend supplier outlet pressures against the selected tank pressure, retain the scenario electricity mix, expose pressure assumptions and overrides, and avoid adding vehicle compression to upstream hydrogen-production inventories. See [hydrogen compression](docs/validity.rst#hydrogen-delivery-pressure-and-compression).
- Count onboard car/scooter chargers once under powertrain and external charging infrastructure once under charger. Reject ambiguous or unassigned impact-source groups instead of returning double-counted or incomplete totals. Add complete-matrix and Brightway parity checks across vehicle families; see [validation](docs/validity.rst#impact-source-grouping).
- Export only reachable foreground chains, reject unsupported 3.9 coal suppliers, and add exact destination-link audits. Forward explicit openLCA method UUID mapping and retain omitted SimaPro noise quantities in audit comments.
- Expose bounded physical-carbon diagnostics separately from legacy non-fossil climate allocation. Support repeatable exhaust CO2 reconciliation with explicit sourced composition; report the default full-oxidation limitation in exports.
- Require explicit matching evidence and calibration/held-out roles in energy comparisons; retain screening exclusions, record fresh completed runs, and fail the audit command on model-run errors.
- Remove automatic Swiss climate substitution for missing bus-country data; require explicit ambient temperatures and validate direct HVAC profiles. Document retained city proxies and thermal-model limits.
- Add explicit electricity consumption mixes with conservative import/re-export tracing, labelled custom-mix alignment, and sourced grid-loss overrides. Retain generation/trade/loss boundaries in provenance.
- Characterize Ethene as exact Ethylene air flows, preserving original matrix positions. Publish emission-table fingerprints and the explicitly unverified provenance of legacy NH3/N2O adjustments.
- Remove the unqualified default 0.4% additional CNG leakage overlay in sibling defaults. Retain upstream and exhaust emissions and explicit residual-loss accounting; verify the delivered-fuel boundary in completed family runs.
- Retain provided, derived, not-applicable and missing input coverage on generated arrays. Reject missing declared inputs for active vehicles before full sizing, including gaps across year interpolation; document explicit zero overrides.
- Limit the public road-fuel catalogue to resolvable delivery chains. Report eleven unavailable or ambiguous choices with explicit reasons at model construction instead of failing after a completed run.
- Correct synthetic methanol diesel carbon-source supplier swaps and the petrol energy-allocation alias. Verify named suppliers in completed inventories across all four vehicle families; see docs/fuel_catalogue.rst.
- Reject overlapping bundled default cells at input loading. Resolve sibling parameter scopes without changing effective values or distributions; custom dictionaries retain explicit first-entry compatibility.
- Retain original model inputs for repeatable completed runs, including PHEV component inputs and selected chemistry-price samples. Preserve explicit input edits and reject ambiguous edits to aggregated PHEV outputs; see `docs/repeated_runs.rst`.
- Correct annual capital recovery and replacement discounting in the shared base cost method; preserve cell-specific purchase-price overrides and finite inactive-lifetime costs. Vehicle subclass formulas are unchanged.
- Preserve constructor-year labels for fuel shares and properties. Align fuel supplies, heating values/densities, combustion CO2 and methane-leakage origin fractions after selecting or reordering completed model years; correct silent blend swaps and single-year inventory failures. Add `model.get_fuel_blend()` and `inventory.fuel_blend` as aligned copies, retain original metadata, and verify family LCIA and repeated annual exports. Older saved fuel-using models without year provenance must be rebuilt; see [scope and migration](docs/usage.rst#fuel-blends-after-year-selection).
- Match battery inventory purchases by exact powertrain, size and year. Prevent mixed-chemistry comparisons from supplying extra batteries to overlapping names such as Medium/Medium SUV and Large/Large SUV; retain replacement mass balance and ignore out-of-scope chemistry entries. Verify completed family inventories, battery impacts and Brightway/SimaPro exports. Regenerate affected multi-size results; see [battery inventory selection](docs/validity.rst#battery-inventory-selection).
- Bill BEVs and PHEV electric operation from grid electricity consumption, including charger losses. Preserve fuel-mode costs, PHEV driving-share weighting and model-specific cost units; verify costs against completed inventory purchases. See [charging cost accounting](docs/validity.rst#charging-cost-accounting).
- Calculate fuel-based SO2 from fuel burned per kilometre, consistently with fuel purchases and CO2. Correct underestimated PHEV emissions caused by dividing stored fuel by combined range; verify petrol/diesel PHEVs, electric-driving shares from 0% to 100%, completed family inventories and annual exports. See [mass balance and migration](docs/validity.rst#sulfur-year-accounting).
- Preserve year-specific sulfur concentrations in fuel-based SO2 inventories instead of summing across selected years. Keep country fallback and fuel assumptions, handle zero concentrations, and return a labelled year array from `get_sulfur_content`. Verify sulfur mass balance, single/multi-year inventory agreement and annual exports across all four vehicle families. See [scope and migration](docs/validity.rst#sulfur-year-accounting).
- Delegate Brightway Excel and SimaPro CSV formatting to Brightpath and add `software="openlca"` foreground JSON-LD ZIP export. Preserve per-year outputs and inventory state; correct foreground database links. SimaPro now uses valid categories, canonical supplier labels and Latin-1 encoding, and warns when omitting unsupported custom noise flows. openLCA warns that ecoinvent providers and characterized elementary flows still need linking. See [export behavior and limits](docs/inventory_export.rst).
- Correct fuel-blend density for mass-fraction shares using additive component volumes. Preserve heating values and mass-based fuel/CO2 accounting while correcting reported litres; verify known-volume batches and completed car, bus, truck and two-wheeler inventories, including pure fuels and year-specific property overrides. See [assumption and checks](docs/validity.rst#fuel-blend-density).
- Restrict the empirical bus HVAC model to its existing 20-degree Celsius cabin assumption. Reject unsupported indoor temperatures before sizing and in the direct energy/HVAC API; accept scalar 20 or twelve all-20 monthly values. Preserve ambient-temperature dependence, overrides and default results. See [scope and migration](docs/validity.rst#cabin-temperature-limitation).
- Separate default hydrogen supply from petrol bioethanol shares. Use the configured primary route (100% natural-gas steam methane reforming) as an explicit fallback assumption for every country and year; preserve user hydrogen mixes. Verify completed car, bus and truck fuel supplies, unchanged driving energy and hydrogen demand, zero direct CO2 and annual exports. See [assumption and verification](docs/validity.rst#default-hydrogen-supply).
- Preserve default biofuel shares above 30% by replacing the universal cap with physical 0--100% bounds. Restore the bundled biomethane shares for Sweden, Norway and Iceland through fuel supply, combustion CO2, methane leakage and exports; retain interpolation, regional fallback and explicit blends. See [scope and verification](docs/validity.rst#default-biofuel-shares).
- Validate fuel-property overrides before sizing: positive heating values and densities, nonnegative CO2 factors, and biogenic fractions within [0, 1]. Reject nonnumeric, nonfinite and malformed values for both components, including zero shares. Normalize year-specific properties and verify their mass/energy balance, fossil/non-fossil CO2 and exported inventories across all four families.
- Reject known fuel types used under an incompatible blend category, such as hydrogen under diesel or petrol. Validate both components, including zero shares, during model construction with category, role and fuel context; retain supported fossil, biofuel and synthetic routes.
- Treat custom fuel blends as overrides of supplied fuel categories, retaining country/year defaults for other selected fuels. Preserve complementary secondary shares and caller data; validate partial blends through completed family runs, fuel suppliers and fossil/non-fossil CO2. Mixed-powertrain comparisons no longer fail because an untouched fuel category is missing.
- Calculate default electricity mixes per vehicle and sample using their own operating lifetime. Keep distinct charging/fuel-production supply paths where needed, and characterize each sample's actual matrix. Preserve custom mixes, export supplier links and provenance; expose labelled `electricity_mix` shares while retaining `mix` as a reporting summary. See [scope and verification](docs/electricity_lifetime.rst).
- Preserve generated vehicle comments and activity-specific sources in SimaPro exports. Use catalog metadata only for absent fields and omit missing-source placeholders. Align string CSV quoting with file exports so empty comments and special characters serialize correctly. Verify CSV metadata in completed car, bus, truck and two-wheeler exports, including selected samples and multiple years.
- Preserve retained and reordered sample labels in LCIA results. Export a single selected numeric or named sample without requiring label zero, keeping exchange amounts and vehicle comments aligned. Reject multi-sample exports with selection instructions; verify completed models, sensitivity ratios and repeated exports across all four vehicle families.
- Share methane-leakage accounting across gas cars, buses and trucks: balance additional fuel purchases with emitted methane, preserve fuel-blend fossil/non-fossil shares, and include both flows in impact totals and exports. Validate active loss rates and retain the existing kg-lost/kg-engine-fuel convention. Document the historical default's possible overlap with upstream station losses; see [boundaries and verification](docs/methane_leakage.rst).
- Correct biological synthetic methane's silent sewage-biomethane substitution. Supply the bundled PEM-hydrogen/atmospheric-CO2 methanation route through an explicit delivery activity, with documented distribution proxies and BioCat's 0.314 kWh/kg compression assumption. Align this route's heating value (49.9 MJ/kg) and combustion CO2 (2.75 kg/kg); verify completed car, bus and truck inventories and repeated exports. See [scope and limitations](docs/biological_methane.rst).
- Correct the shared FCEV cost projection to update the fuel-cell-stack price without overwriting the hydrogen-tank price. Retain the existing curves and sampled factors; car and bus overrides and the normal truck workflow are unaffected.
- Retain projected-cost uncertainty with seeded input samples for cars, buses and two-wheelers. Preserve factors through selection, interpolation and serialization without global RNG draws; keep static/sensitivity factors deterministic and explicit prices authoritative. Single stochastic samples now retain uncertainty, including `stochastic(1)`; regenerate old stochastic cost results.
- Validate triangular modes and bounds when loading parameter records, with year and vehicle context in errors. Test sampling of each vehicle family's complete defaults before scope selection, including the repaired truck cost distributions.
- Align automatic component-cost projections by year and sample, correcting mixed-year prices in multi-year uncertainty and sensitivity runs. Keep the price curves, uncertainty draws and explicit battery-cost overrides; verify static reference agreement and unchanged physical/inventory results.
- Preserve explicit generic and selected-chemistry battery unit costs through chemistry selection and cost projection. Add scoped `battery_costs` constructor inputs, labelled input provenance and effective-default sensitivity; leave existing default price trajectories unchanged. Reject combined-only PHEV prices that aggregation would discard.

### Data and provenance

- Refresh national electricity generation using attributed Ember history and three explicit GECO 2025 scenarios through 2070, with 211 geographic codes, validated shares, source hashes and reproducible import/audit scripts. Preserve the former table as `legacy`; disclose regional projections, coarse LCI proxies, source exclusions and GECO residual reconciliation. Hold refreshed endpoints across complete vehicle lifetimes and retain scenario/loss provenance in exports. TYNDP 2026 remains an audited candidate pending reliable LCI mappings. See [data, assumptions and reproduction](docs/electricity_scenarios.rst).

### Documentation and verification

- Split the installed vehicle-family tests across three CI jobs while retaining every test module, packaged-resource check and offline smoke case. Keep the existing test-process and job limits; record each job's test selection for coverage auditing.
- Make installed-test subprocess limits configurable with `--test-timeout` (1800 seconds by default, 2400 in the family workflow). Keep 900-second build/install limits and the 60-minute family job cap; log test names and the 20 slowest durations to diagnose slow suites.
- Preserve electricity CSV/YAML bytes and their recorded hashes on Windows with explicit LF checkout attributes, including the hashed hydrogen recipe. Write temperature-test CSV fixtures without platform newline translation, preventing spurious blank rows and parsing failures.

### Known limitations

- Electrochemical synthetic methane and other unavailable fuel routes are excluded from the supported catalogue and rejected before modelling; their missing suppliers still need scientifically justified mappings.
- Ethene uses exact Ethylene characterization. HBEFA extraction-version provenance, coefficient derivation and legacy NH3/N2O adjustments remain incompletely verified.
- Seeded parameter draws do not seed every downstream stochastic cost adjustment. Build fresh models for independent runs.

See [release preparation](RELEASING.md) for coordinated versions and verification.

## [1.3.6] - 2026-10-08

### Compatibility and installation

- Require Python 3.12 (`>=3.12,<3.13`); older Python environments must be recreated.
- Use NumPy `>=1.26.4,<2` through the shared runtime.
- Build wheels and source distributions from centralized `pyproject.toml` metadata.
- Keep core model/LCIA use independent of Brightway; install `excel` or `brightway` extras for export. The Brightway extra targets the legacy stack (`bw2io<0.9`, `bw2data<4`, `bw2calc<2`).
- Align documentation versions with the package version and provide complete documentation-build dependencies.

### Model and inventory changes

- Separate stored battery energy, terminal DC energy and grid charging electricity; correct regenerative recovery, shaft/input energy balance and regenerative power limits.
- Restore paired VECTO speed/grade traces and duration conventions; interpret numeric gradient overrides as degrees and validate cycle inputs.
- Correct efficiency-map load accounting and add opt-in petrol start-stop/fuel-cut controls for passenger cars.
- Preserve fuel blend suppliers and shares through inventories and export; sum identical suppliers and compute PHEV fossil/non-fossil CO2 from fuel actually burned.
- Correct chromium emission identities, NMHC speciation, energy scaling and per-sample lifetime deterioration when translating hot pollutant factors into inventories.
- Restrict capacity and range overrides to selected vehicles and retain battery physical properties when chemistry-specific cost metadata is absent.
- Validate parameter records, coordinates, fuel blends and functional-unit loads; preserve caller-owned inputs and nested model selections.
- Bound sizing iterations per vehicle/sample, support zero-rate capital recovery, and make seeded input sampling local and reproducible.
- Preserve every year and the original inventory on repeated exports; align sample-specific passenger and tonne-kilometre normalization.

### Data and provenance

- Add reproducible 2025 measurement catalogs, cycle/road-load diagnostics, temporal continuity checks and BEV battery-sizing audits.
- Support grouped temporal uncertainty and retain original affected parameter records with provenance.
- Continue the IAM scenario names introduced in 1.3.5: `SSP2-NPi`, `SSP2-PkBudg1000`, `SSP2-PkBudg650`, and `static`. Legacy 1150/500 names remain rejected.

### Documentation and verification

- Add current installation and executable 2025 quick-start examples, migration notes and a release checklist.
- Record calibration scope, measurement boundaries and numerical consistency separately from empirical validation.
- Verify built wheels and sdist-built wheels, packaged resource hashes, installed tests with export extras and offline core-only model/LCIA smoke runs.

### Known limitations

- The electrochemical synthetic-methane supplier is absent from the bundled inventory index and raises a visible mapping error.
- Generic NMVOC characterization is used for ethene where the bundled biosphere index has no exact flow; HBEFA source-version provenance remains incomplete.
- Seeded parameter draws do not seed every downstream stochastic cost adjustment. Build fresh models for independent runs.

See [validation](docs/validity.rst) and [release preparation](RELEASING.md) for scope and verification instructions.

## 1.3.5 - 2026-04-29

### Added

- Added `AGENTS.md` with repository guidance for automated agents, including the `carculator` conda environment.
- Added a reproducible Brightway workflow at `dev/update_iam_b_matrices.py` to regenerate IAM B matrices from the `ecoinvent-3.12-cutoff` Brightway project.
- Added `dev/compare_iam_b_matrices.py` to compare current IAM B matrices against a previous git ref, including legacy scenario filename mapping.
- Added regression coverage for accepted and rejected IAM background scenario names.

### Changed

- Replaced public IAM scenario names `SSP2-PkBudg1150` and `SSP2-PkBudg500` with `SSP2-PkBudg1000` and `SSP2-PkBudg650`.
- Updated IAM characterized emission factors in all B matrix files using updated ecoinvent 3.12 cutoff-based Brightway databases.
- Used `SSP2-NPi` matrices for historical years 2005, 2010, and 2020 in the `SSP2-PkBudg1000` and `SSP2-PkBudg650` scenario files.
- Preserved existing custom noise characterization values where no Brightway LCIA method is available.
- Updated documentation to describe current IAM scenarios and ReCiPe 2016 (H) characterization.
- Bumped the package version from `1.3.4` to `1.3.5`.

### Fixed

- Avoided package import failures from eager `bw2io` imports by lazily loading `ExportInventory`.
- Ensured `pip` is available in the conda build host environment.
- Aligned runtime dependencies across packaging files.
- Hardened shared base class behavior used by downstream packages.
- Fixed numerical edge cases in shared calculations.
- Parsed inventory labels safely.
- Returned all SimaPro yearly exports.
- Ignored macOS `.DS_Store` metadata files.

### Notes

- IAM matrix updates were intentionally limited to activities present in the original `ecoinvent-3.12-cutoff` database.
- Direct elementary-flow columns were updated where matching biosphere flows and LCIA characterization factors were available.
- Temporary IAM matrix comparison CSV reports under `tmp/` are local analysis outputs and are not part of the tracked release.
