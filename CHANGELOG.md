# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-11-30

### Added

- Native RMS standard controls: SEXS excitation with load compensation (Xc), incremental TGOV1 governor, IEEE alternator-rectifier excitation (AC1A, AC4A), PSS2B ports and IEEEG3 in the standard registry.
- WECC second-generation converter controls (REGC_A, REEC_B) and voltage, frequency and ROCOF generator protection.
- Dynamic on-load tap changing during RMS simulation.
- Load models with transient voltage recovery and filtered local frequency, constant PQ injection for static generators, and absolute MW and Mvar load steps at a bus.
- RMS initialization from a seeded load flow stored in the network document, so native models run by API and from the desktop interface without an external manifest.
- Frame adapter plugin registry for compiled dynamic frames.
- Window placement that survives monitor changes in the desktop interface.

### Changed

- Continuous-time RMS solver samples accepted steps and resolves algebraic states on both sides of discrete events.
- Test workflow installs the build dependencies required by the distribution tests.

## [0.1.0] - 2026-11-17

### Changed

- Public typed study results serialize their common header, named stable tables, and summary rather than engine-specific payload fields.

### Added

- Python tools for loading network models and running power-system studies.
- AC load-flow, contingency, short-circuit, and dynamic-study capabilities.
- A desktop interface, command-line tools, and an MCP server interface.
- An included IEEE 39-bus case with documented provenance.
- Structured outputs for reproducible studies and result export.


The importers accept user-supplied CSV element-table exports. Comparisons use external references supplied by the user. External reference data and results are not distributed. Set `POWER_MACHINE_REF_IEEE39` to your export directory. Dependent features report `reference_data_not_included` when data is absent.
