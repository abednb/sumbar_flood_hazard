"""
test_senyar_event_forcing.py
============================
Validates Siklon Senyar (November 2025) fused rainfall NetCDF compatibility with the
HydroMT-SFINCS standalone pipeline (`scripts/sfincs_standalone_pipeline.py`).
"""

from pathlib import Path
import shutil
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from scripts.sfincs_standalone_pipeline import (
    format_output_rp,
    prepare_sfincs_direct_rain_forcing,
)


SENYAR_NC = Path("data/rainfall/rainfall_senyar2025_hourly.nc")
RP100_NC = Path("data/rainfall/rainfall_rp100_hourly.nc")
_BASE_CANDIDATES = [Path("models_sfincs_standalone/DAS_106"), Path("models_sfincs_standalone/DAS_101")]
BASE_MODEL_DIR = next((p for p in _BASE_CANDIDATES if (p / "sfincs.inp").exists()), None)


@pytest.mark.parametrize(
    "raw_tag, expected",
    [
        ("rp100", "RP100"),
        ("100", "RP100"),
        ("senyar2025", "SENYAR2025"),
        ("Senyar_2025", "SENYAR_2025"),
    ],
)
def test_format_output_rp_supports_named_events(raw_tag, expected):
    assert format_output_rp(raw_tag) == expected


@pytest.mark.skipif(not (SENYAR_NC.exists() and RP100_NC.exists()), reason="Local Sumbar rainfall NetCDFs not present")
def test_senyar_netcdf_matches_repo_data_contract():
    with xr.open_dataset(RP100_NC) as ds_ref, xr.open_dataset(SENYAR_NC) as ds_sen:
        assert "precip" in ds_sen.data_vars
        assert "spatial_ref" in ds_sen.data_vars

        p_sen = ds_sen["precip"]
        p_ref = ds_ref["precip"]

        # Exact spatial grid parity (0.05 deg EPSG:4326 covering all 17 Sumbar DAS clusters)
        assert p_sen.dims == p_ref.dims == ("lat", "lon", "time")
        assert np.allclose(ds_sen["lat"].values, ds_ref["lat"].values, atol=1e-6)
        assert np.allclose(ds_sen["lon"].values, ds_ref["lon"].values, atol=1e-6)

        # Temporal & physical integrity checks (168 hourly UTC steps: 2025-11-22..2025-11-28)
        assert p_sen.sizes["time"] == 168
        times = pd.to_datetime(ds_sen["time"].values)
        assert times[0] == pd.Timestamp("2025-11-22 00:00:00")
        assert times[-1] == pd.Timestamp("2025-11-28 23:00:00")
        assert p_sen.attrs.get("units") == "mm/hr"

        vals = p_sen.values
        assert np.all(np.isfinite(vals)), "Siklon Senyar NetCDF must contain zero NaNs/Infs"
        assert float(vals.min()) >= 0.0, "Rainfall intensity cannot be negative"
        assert 400.0 <= float(vals.sum(axis=2).max()) <= 1500.0, "7-day peak total outside realistic cyclone bounds"


@pytest.mark.skipif(not (SENYAR_NC.exists() and BASE_MODEL_DIR is not None), reason="Local Senyar NetCDF or DAS base model not present")
def test_prepare_sfincs_forcing_auto_detects_senyar_timeline(tmp_path):
    """
    End-to-end dry-run of prepare_sfincs_direct_rain_forcing on a temp copy of an existing
    built base model (e.g., DAS_106) using default synthetic storm args (storm_hours=24,
    tstart='20240101 000000') to prove auto-event timeline detection, volume conservation,
    CNB infiltration, and zero padding.
    """
    das_id = BASE_MODEL_DIR.name
    tmp_models = tmp_path / "models"
    shutil.copytree(BASE_MODEL_DIR, tmp_models / das_id)

    prepare_sfincs_direct_rain_forcing(
        das_id=das_id,
        return_periods=["senyar2025"],
        base_model_dir=str(tmp_models),
        rainfall_dir="data/rainfall",
        # Deliberately pass standard notebook defaults to test auto-event detection!
        storm_hours=24,
        recession_hours=None,
        tref="20240101 000000",
        tstart="20240101 000000",
        infiltration_mode="cnb",
        coastal_mhhw_m=0.80,
    )

    case_dir = tmp_models / f"{das_id}_senyar2025"
    assert (case_dir / "sfincs.inp").exists()
    assert (case_dir / "precip_2d.nc").exists()
    assert (case_dir / "sfincs.smax").exists()
    assert (case_dir / "sfincs.seff").exists()
    assert (case_dir / "sfincs.ks").exists()

    inp_text = (case_dir / "sfincs.inp").read_text(encoding="utf-8")
    assert "tref                 = 20251122 000000" in inp_text
    assert "tstart               = 20251122 000000" in inp_text

    with xr.open_dataset(case_dir / "precip_2d.nc") as pds:
        pvar = "precip_2d" if "precip_2d" in pds else list(pds.data_vars)[0]
        arr = pds[pvar].values
        assert np.all(np.isfinite(arr))
        # Post-storm recession timesteps (>= hour 168) must be strictly 0.0
        assert np.all(arr[168:] == 0.0), "Post-storm recession timesteps must be strictly zero!"
        # Mean cumulative rainfall over DAS_106 / DAS_101 should reflect fused Siklon Senyar (~350-900 mm)
        mean_tot = float(arr.sum(axis=0).mean())
        assert 350.0 < mean_tot < 950.0, f"Unexpected {das_id} Senyar mean total: {mean_tot:.1f} mm"
        assert "netamprfile          = precip_2d.nc" in inp_text
        assert pds[pvar].dtype == np.float32


def test_streamed_precip_matches_hydromt_forcing_and_respects_small_chunks(tmp_path):
    """
    Verifies _write_streamed_precip_2d_nc matches standard xarray/hydromt reprojection across
    multi-chunk streaming and zero-recession padding while avoiding 3D MemoryError spikes.
    """
    import rioxarray  # noqa: F401
    from scripts.sfincs_standalone_pipeline import _write_streamed_precip_2d_nc

    times = pd.date_range("2025-11-22 00:00:00", periods=10, freq="1h")
    lats = np.linspace(-1.0, -0.5, 6)
    lons = np.linspace(100.0, 100.5, 6)
    rng = np.random.default_rng(42)
    src_data = rng.uniform(0.0, 20.0, size=(10, 6, 6)).astype(np.float32)

    precip_da = xr.DataArray(
        src_data,
        coords={"time": times, "lat": lats, "lon": lons},
        dims=("time", "lat", "lon"),
        attrs={"units": "mm/hr", "long_name": "Precipitation rate"},
    )
    precip_da.raster.set_crs(4326)

    # Target UTM 47S grid (~20x20 -> 400 px -> ~1.6 KB/step; target_chunk_mb=0.004 forces 2-3 step chunks)
    xs = np.linspace(610000.0, 650000.0, 20)
    ys = np.linspace(9890000.0, 9940000.0, 20)
    grid_ds = xr.Dataset(coords={"y": ys, "x": xs})
    grid_ds.raster.set_crs(32747)

    out_nc = tmp_path / "precip_2d.nc"
    time_coords = pd.date_range("2025-11-22 00:00:00", periods=15, freq="1h")
    tref_dt = pd.Timestamp("2025-11-22 00:00:00")

    mean_mm = _write_streamed_precip_2d_nc(
        precip_nc_path=out_nc,
        precip_da=precip_da,
        sf_grid=grid_ds,
        time_coords=time_coords,
        tref_dt=tref_dt,
        arf_factor=0.95,
        target_chunk_mb=0.004,
    )

    ref = (
        precip_da.reindex(time=time_coords, fill_value=0.0).astype(np.float32) * np.float32(0.95)
    )
    ref.raster.set_crs(4326)
    ref_reproj = ref.raster.reproject_like(grid_ds, method="nearest").fillna(0.0).astype(np.float32)

    with xr.open_dataset(out_nc) as ds_out:
        assert "Precipitation" in ds_out.data_vars
        assert ds_out["Precipitation"].dtype == np.float32
        assert ds_out["Precipitation"].shape == (15, 20, 20)
        assert np.allclose(ds_out["Precipitation"].values, ref_reproj.values, atol=1e-5)
        assert np.all(ds_out["Precipitation"].values[10:] == 0.0)
        assert np.isclose(mean_mm, float(ref_reproj.sum(dim="time", dtype=np.float64).mean().values), rtol=1e-5)
