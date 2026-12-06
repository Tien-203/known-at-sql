# v0.1.0 release review

- **Scope.** Standalone local auditor for a bounded DuckDB contract, with a deterministic synthetic simulator. Evidence addresses only the supplied histories, model and cutoffs.
- **Implementation.** A separate engine track built the CLI and replay. A simulator track supplied literal expected results and an independent manual baseline. Both tracks exercised the release through its command-line entry points.
- **Independent review.** Review identified a bootstrap failure on the pinned DuckDB release, timestamp precision and type-conversion issues, and a risk of silently dropping source SQL semantics while copying tables. The release verifies hardened session settings, applies UTC before locking configuration and rejects unsupported temporal representations and source definitions.
- **Verification.** Run `python -m unittest discover -s tests -v` from the source tree. The synthetic comparison has ten cases with six changed, three unchanged and one indeterminate result. The demo reproduces 30 and 46 and identifies the late order first available at 11:40 UTC.
- **Limitations.** Row reversions test individual dependence in the audit snapshot. Joint changes may need further investigation. A retained-history assertion cannot verify an omitted revision. The synthetic comparisons provide no evidence about production adoption or operator time saved.

## Tracked release manifest

- `.gitignore`
- `CHANGELOG.md`
- `LICENSE`
- `README.md`
- `RELEASE.md`
- `SECURITY.md`
- `known_at_sql/__init__.py`
- `known_at_sql/__main__.py`
- `known_at_sql/engine.py`
- `requirements.txt`
- `simulator/__init__.py`
- `simulator/__main__.py`
- `simulator/generate.py`
- `simulator/manual.py`
- `tests/test_contract.py`
- `tests/test_simulator.py`
