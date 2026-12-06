"""What an exoplanet-candidates dossier says about its own measurements, for REST and MCP.

The stored report payload is the whole candidate.json, so nothing is lost in storage; this
module decides what reaches API consumers. Blocks the contract defines are passed through
unchanged (catalogue association, host context, the 1.3 shape-uncertainty fit, the signal's
measurements) rather than re-modelled, so their units, scopes, statuses and limits arrive as
the publisher wrote them. The one addition is `uncertainty`, which states for each measured
quantity whether an error was reported or is unavailable: null is never zero.
"""

from __future__ import annotations

from typing import Any

DOSSIER_SOURCE_PREFIX = "git:"
MEASUREMENTS = ("period_d", "epoch_btjd", "duration_h", "depth_ppm")
SIGNAL_FIELDS = (
    *MEASUREMENTS,
    "epoch_bjd_tdb",
    "bjd_offset",
    "time_scale",
    "covariance_epoch_period_d2",
    "covariance_method",
    "model",
    "sectors",
    "covered_events",
    "limits",
)


def _uncertainty(signal: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in MEASUREMENTS:
        m = signal.get(name)
        if not isinstance(m, dict) or m.get("value") is None:
            out[name] = "not_measured"
        else:
            out[name] = "reported" if m.get("error") is not None else "unavailable"
    out["covariance_epoch_period_d2"] = (
        "reported" if signal.get("covariance_epoch_period_d2") is not None else "unavailable"
    )
    return out


def dossier_context(
    source_name: str, source_key: str, commit_sha: str | None, raw: Any
) -> dict[str, Any] | None:
    """The contract-level context of one dossier report, or None for other sources."""
    if not source_name.startswith(DOSSIER_SOURCE_PREFIX) or not isinstance(raw, dict):
        return None
    if "schema_version" not in raw or not isinstance(raw.get("signal"), dict):
        return None
    signal = raw["signal"]
    target = raw.get("target") if isinstance(raw.get("target"), dict) else {}
    fit = raw.get("fit") if isinstance(raw.get("fit"), dict) else None
    return {
        "dossier_id": source_key,
        "schema_version": raw.get("schema_version"),
        "dossier_version": raw.get("version"),
        "commit_sha": commit_sha,
        "target": {
            "tic": target.get("tic"),
            # Decimal string as published; Gaia DR3 ids exceed float precision
            "gaia_dr3": target.get("gaia_dr3"),
            "catalogue_association": target.get("catalogue_association"),
            "coordinates": target.get("coordinates"),
        },
        "signal": {k: signal[k] for k in SIGNAL_FIELDS if k in signal},
        "uncertainty": _uncertainty(signal),
        # Schema 1.3: full conditional epoch/period/duration/ingress covariance of the saved
        # trapezoid fit; physical_parameters_status says no physical transit model was fitted
        "fit": fit,
        "physical_parameters_status": fit.get("physical_parameters_status") if fit else None,
        # Schema 1.2+: catalogue stellar parameters of the aperture target, not of a verified
        # host; status/parameter_scope/dilution say so
        "host": raw.get("host") if isinstance(raw.get("host"), dict) else None,
    }


def stellar_parameter_scope(contexts: list[dict[str, Any]]) -> str | None:
    """'catalogue_aperture_target' when a dossier declares its stellar values unresolved."""
    for ctx in contexts:
        host = ctx.get("host") or {}
        if host.get("parameter_scope") and host.get("status") == "unresolved":
            return str(host["parameter_scope"])
    return None
