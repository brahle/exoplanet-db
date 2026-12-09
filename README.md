# exoplanet-db

AI agent-friendly, lightweight exoplanet database and public portal with first-class reproducibility tracking, a Model Context Protocol (MCP) server, multi-source ingestion, homelab deployment on `marica`, and an observation candidate priority queue.

## Features

- **Agent-First REST & MCP Surfaces**: Clean structured JSON API and Model Context Protocol (Streamable HTTP + stdio) tailored for LLM agents (Antigravity, Cursor, Claude).
- **First-Class Reproducibility**: Tracks independent signals, verification receipts, pipeline versions, and reproducibility tiers.
- **Epistemic Honesty**: Dispositions (`unclassified_transit_like_signal`, `known_signal`, `planet_candidate`, `validated_planet`, `false_positive`), source localisation, and scientific limits are mandatory first-class fields on every candidate. `check_novelty` returns verifiable evidentiary snapshots rather than booleans.
- **Multi-Source Ingestion**:
  - NASA Exoplanet Archive TAP (`ps` individual references as Reports, `pscomppars` composite view, `toi`).
  - ExoFOP TOIs & Community TOIs (CTOIs).
  - Curated community discoveries (`eumemic/exoplanets` CC BY 4.0): every row of its candidate tables,
    counted or not, as a report with its tier as published and its commit, file, row and SHA-256s.
    Rows that contradict the documented columns are rejected and listed in the snapshot. Its verdict
    never overrides an exoplanet-candidates dossier; disagreements are listed as disposition conflicts.
    Counted tiers M, S, N and L1 set the planet score's base; a tier label outside eumemic's documented
    set fails both the ingest step and the score step rather than being scored as "not counted".
    A report whose key no pinned table publishes any more is retired by the nightly ingest, never
    deleted: it gets `valid_to` and a `retirement` record (superseded or retracted, why, replacing
    keys, retiring snapshot) and moves to `retired_sources`. A row that is still listed but rejected
    keeps its last good report (snapshot `reports_held`).
  - Versioned Git candidate dossiers (`brahle/exoplanet-candidates`). Each `candidate.json` is validated
    against the contract its `schema_version` names (1.0-1.4, copied unchanged with their hashes from
    the commit in `src/exoplanet_db/schemas/candidate_contracts/SOURCE.json`); unknown versions are
    rejected. `get_candidate_dossier` and `/v1/candidates/{id}` return each dossier's association, host
    context, covariance and schema 1.3 shape uncertainty as published. Each re-ingest rebuilds a
    signal's dossier limit lines from the current dossiers; lines from NASA, ExoFOP and eumemic stay.
  - Eclipsing-binary and variable-star reference catalogues via VizieR (TESS EBs, TESS Ten Thousand EBs, Gaia DR3 eclipsing binaries, AAVSO VSX), used for contamination checks in `check_novelty`; each load records its VizieR requests and response hashes (`/v1/snapshots/{id}`): SHA-256 of the exact response and `data_sha256` of its data rows alone, which a re-fetch of a fixed release reproduces (`scripts/verify_vizier_snapshot.py`). VSX, which VizieR replaces in place each month, is also archived byte for byte (gzip, content-addressed) in S3-compatible storage when `RAW_ARCHIVE_S3_ENDPOINT`, `_BUCKET`, `_ACCESS_KEY` and `_SECRET_KEY` are set (optional `_REGION`, `_PREFIX`); without them the snapshot records `raw_archive.status = not_configured`.
    Gaia DR3 entries keep the exact 64-bit `source_id`, period = 1/Freq, and the primary-eclipse
    epoch (TimeRef + PhaseE1/Freq) as derived on Gaia's BJD_TCB and converted to BJD_TDB.
    Responses are hashed, not archived.
  - Gaia DR3 non-single-star two-body orbits (VizieR I/357, all 12 `nss_two_body_orbit` model types, 443,205 rows) as dated counter-evidence: `check_novelty` lists them under `counter_evidence` and candidate details under `counter_evidence.gaia_dr3_nss` (model type, period and error, K1, eccentricity, snapshot_id, retrieval date). Gaia gives a periastron time, not a transit epoch, so `epoch_relation` is always `unknown`. They never set a novelty status, `variable_matches` or `planet_score`. Loaded once per loader version (`--source gaia_nss` forces a reload).
- **Coherent Ephemeris & Priority Scheduling**: Predicts topocentric transit ingress/egress in UTC via Astropy barycentric corrections ($\pm 8.3\text{ min}$) and propagates timing uncertainty using full covariance matrices $\sigma_T(N)^2 = \sigma_{T_0}^2 + N^2 \sigma_P^2 + 2N \cdot \text{cov}(T_0, P)$. Strictly rejects composite parameter mixtures.
- **Homelab Production Ready**: Deployed on `marica` via MicroK8s, CloudNativePG (CNPG) PostgreSQL, Vault secrets, MinIO evidence storage, Traefik rate limiting, and ArgoCD GitOps.

## Local Setup

```bash
uv sync --all-extras
uv run pytest tests/unit/
```

## Attribution & Licenses

- Project code: [MIT License](LICENSE).
- NASA Exoplanet Archive data: Courtesy of NASA Exoplanet Archive / Caltech-IPAC.
- Community catalogue data from `eumemic/exoplanets`: [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- Variable-star catalogues: this research has made use of the VizieR catalogue access tool, CDS, Strasbourg, France, and of the International Variable Star Index (VSX) database, operated at AAVSO, Cambridge, Massachusetts, USA (Watson et al. 2006). Gaia DR3 eclipsing binaries: Mowlavi et al. 2023; Gaia data are distributed under [CC BY-NC 3.0 IGO](https://www.cosmos.esa.int/web/gaia-users/license), credit ESA/Gaia/DPAC: this work has made use of data from the European Space Agency (ESA) mission Gaia (https://www.cosmos.esa.int/gaia), processed by the Gaia Data Processing and Analysis Consortium (DPAC, https://www.cosmos.esa.int/web/gaia/dpac/consortium). Funding for the DPAC has been provided by national institutions, in particular the institutions participating in the Gaia Multilateral Agreement. Gaia DR3 non-single stars: Gaia Collaboration, Arenou et al. 2023 (same Gaia terms). TESS EBs: Prša et al. 2022. TESS Ten Thousand EBs: Kostov et al. 2025.
