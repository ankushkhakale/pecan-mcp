"""Synthetic, real-backend coverage for bounded NetCDF inspection."""

import json
import os
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from pecan_mcp.client import PecanClient
from pecan_mcp import netcdf as inspector


@pytest.fixture
def science():
    pytest.importorskip("h5py")
    return pytest.importorskip("netCDF4"), pytest.importorskip("numpy")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in ("PECAN_API_URL", "PECAN_API_USER", "PECAN_API_PASSWORD"):
        monkeypatch.delenv(key, raising=False)


def generate(tmp_path, science, populate, *, format="NETCDF4"):
    netcdf, np = science
    path = tmp_path / "generated.nc"
    with netcdf.Dataset(path, "w", format=format) as dataset:
        populate(dataset, np)
    return path


def by_name(result, name):
    return next(variable for variable in result["variables"] if variable["name"] == name)


def assert_json(result):
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("format,expected", [("NETCDF3_CLASSIC", "NetCDF-3"), ("NETCDF3_64BIT_OFFSET", "NetCDF-3"), ("NETCDF4", "NetCDF-4")])
async def test_real_formats_have_actual_statistics_and_metadata(tmp_path, science, format, expected):
    def populate(dataset, np):
        dataset.createDimension("time", 4)
        time = dataset.createVariable("time", "f8", ("time",))
        time.units = "days since 2004-01-01 00:00:00"
        time[:] = [0, 1, 2, 3]
        flux = dataset.createVariable("NPP", "f8", ("time",))
        flux.units = "kg m-2 s-1"
        flux.long_name = "Net primary productivity"
        flux[:] = [0, 2, 4, 6]
        dataset.title = "A real generated dataset"
    path = generate(tmp_path, science, populate, format=format)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"] is True
    assert result["format"] == expected
    assert result["size_bytes"] == path.stat().st_size
    assert result["dimensions"] == {"time": 4}
    assert result["global_attributes"]["title"] == "A real generated dataset"
    flux = by_name(result, "NPP")
    assert flux["shape"] == [4]
    assert flux["units"] == "kg m-2 s-1"
    assert flux["long_name"] == "Net primary productivity"
    assert (flux["count"], flux["finite_count"], flux["nan_count"], flux["inf_count"]) == (4, 4, 0, 0)
    assert (flux["min"], flux["mean"], flux["median"], flux["max"]) == (0, 3, 3, 6)
    assert flux["zero_fraction"] == 0.25
    assert not any(result["sanity_flags"].values())
    assert result["time_info"]["decoded_start"] == "2004-01-01T00:00:00"
    assert result["time_info"]["decoded_end"] == "2004-01-04T00:00:00"
    assert_json(result)


async def test_compressed_arrays_mask_fill_and_nonfinite_values(tmp_path, science):
    def populate(dataset, np):
        dataset.createDimension("t", 7)
        variable = dataset.createVariable("flux", "f8", ("t",), zlib=True, fill_value=-999)
        variable[:] = [0, 2, np.nan, np.inf, -np.inf, -999, 4]
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"]
    variable = by_name(result, "flux")
    assert (variable["count"], variable["finite_count"], variable["nan_count"], variable["inf_count"]) == (7, 3, 2, 2)
    assert (variable["min"], variable["mean"], variable["median"], variable["max"]) == (0, 2, 2, 4)
    assert variable["zero_fraction"] == pytest.approx(1 / 3)
    assert result["sanity_flags"]["contains_nan"]
    assert result["sanity_flags"]["contains_inf"]
    assert_json(result)


@pytest.mark.parametrize("values,zero", [([0, 0, 0], True), ([7, 7, 7], False)])
async def test_model_flatline_flags_distinguish_zero_and_nonzero(tmp_path, science, values, zero):
    def populate(dataset, np):
        dataset.createDimension("t", 3)
        dataset.createVariable("flux", "f8", ("t",))[:] = values
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["sanity_flags"]["constant_flatline"]
    assert result["sanity_flags"]["all_zeros"] is zero
    assert by_name(result, "flux")["is_constant"] is True


async def test_scalar_and_constant_coordinates_are_not_model_flatlines(tmp_path, science):
    def populate(dataset, np):
        dataset.createDimension("lat", 3)
        dataset.createVariable("lat", "f8", ("lat",))[:] = [0, 0, 0]
        dataset.createVariable("parameter", "f8").assignValue(3)
        auxiliary = dataset.createVariable("auxiliary", "f8", ("lat",))
        auxiliary.standard_name = "longitude"
        auxiliary[:] = [0, 0, 0]
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert by_name(result, "parameter")["shape"] == []
    assert by_name(result, "parameter")["mean"] == 3
    assert not result["sanity_flags"]["constant_flatline"]
    assert not result["sanity_flags"]["all_zeros"]


async def test_empty_time_and_all_invalid_values_are_warning_free(tmp_path, science):
    def populate(dataset, np):
        dataset.createDimension("time", None)
        dataset.createVariable("time", "f8", ("time",)).units = "days since 2004-01-01"
        dataset.createDimension("t", 3)
        dataset.createVariable("invalid", "f8", ("t",))[:] = [np.nan, np.inf, -np.inf]
    path = generate(tmp_path, science, populate)
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"]
    assert result["sanity_flags"]["empty_time_axis"]
    assert result["time_info"]["count"] == 0
    assert result["time_info"]["decoded_start"] is None
    for name in ("time", "invalid"):
        variable = by_name(result, name)
        assert variable["finite_count"] == 0
        assert all(variable[key] is None for key in ("min", "mean", "median", "max", "zero_fraction", "is_constant"))
    assert_json(result)


@pytest.mark.parametrize("unit,step", [("days", 1), ("hours", 24), ("seconds", 86400)])
@pytest.mark.parametrize("detection", ["name", "axis", "standard_name", "units"])
async def test_cf_time_detection_and_finite_bounds(tmp_path, science, unit, step, detection):
    name = "time" if detection == "name" else "clock"
    def populate(dataset, np):
        dataset.createDimension("t", 5)
        variable = dataset.createVariable(name, "f8", ("t",))
        variable.units = f"{unit} since 2004-01-01 00:00:00"
        if detection == "axis":
            variable.axis = "T"
        elif detection == "standard_name":
            variable.standard_name = "time"
        variable[:] = [2 * step, np.nan, np.inf, 0, step]
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    time = result["time_info"]
    assert time["variable_name"] == name
    assert (time["min"], time["max"], time["count"]) == (0, 2 * step, 5)
    assert time["decoded_start"] == "2004-01-01T00:00:00"
    assert time["decoded_end"] == "2004-01-03T00:00:00"
    assert_json(result)


@pytest.mark.parametrize("units,calendar", [("nonsense", "standard"), ("days since not-a-date", "standard"), ("days since 2004-01-01", "not-a-calendar")])
async def test_invalid_cf_metadata_retains_numeric_bounds_without_inventing_dates(tmp_path, science, units, calendar):
    def populate(dataset, np):
        dataset.createDimension("t", 2)
        variable = dataset.createVariable("time", "f8", ("t",))
        variable.units, variable.calendar = units, calendar
        variable[:] = [0, 1]
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"]
    assert (result["time_info"]["min"], result["time_info"]["max"]) == (0, 1)
    assert result["time_info"]["decoded_start"] is None
    assert result["time_info"]["decoded_end"] is None
    assert result["notes"]
    assert_json(result)


async def test_groups_strings_and_variable_length_values_have_safe_metadata(tmp_path, science):
    def populate(dataset, np):
        group = dataset.createGroup("canopy")
        group.createDimension("t", 2)
        group.createVariable("flux", "f8", ("t",))[:] = [2, 4]
        group.createVariable("label", str, ("t",))[:] = np.array(["first", "second"], dtype=object)
        variable_type = dataset.createVLType(np.int32, "ragged_type")
        ragged = group.createVariable("ragged", variable_type, ("t",))
        ragged[0] = np.array([1, 2], dtype=np.int32)
        ragged[1] = np.array([3], dtype=np.int32)
        group.description = "Nested output"
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"]
    assert result["dimensions"]["canopy/t"] == 2
    assert result["global_attributes"]["canopy/description"] == "Nested output"
    assert by_name(result, "canopy/flux")["mean"] == 3
    for name in ("canopy/label", "canopy/ragged"):
        variable = by_name(result, name)
        assert variable["count"] == 2
        assert variable["mean"] is None
        assert variable["nan_count"] is None
    assert_json(result)


async def test_global_attribute_output_is_bounded_and_strict_json(tmp_path, science):
    def populate(dataset, np):
        dataset.description = "x" * 2048
        dataset.nonfinite = np.array([np.nan, np.inf, -np.inf])
        for index in range(100):
            dataset.setncattr(f"attribute_{index}", "value")
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"]
    assert len(result["global_attributes"]) <= 64
    assert len(result["global_attributes"]["description"]) <= 512
    assert result["global_attributes"]["nonfinite"] == [None, None, None]
    assert_json(result)


async def test_compressed_expansion_limit_returns_no_partial_statistics(tmp_path, science, monkeypatch):
    def populate(dataset, np):
        dataset.createDimension("t", 10000)
        dataset.createVariable("small_first", "f8").assignValue(3)
        dataset.createVariable("compressed", "f8", ("t",), zlib=True)[:] = np.zeros(10000)
    path = generate(tmp_path, science, populate)
    monkeypatch.setattr(inspector, "MAX_NUMERIC_BYTES", 1024)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert not result["ok"]
    assert result["error"]["code"] == "inspection_limit"
    assert "variables" not in result
    assert_json(result)


async def test_real_api_binary_stream_is_inspected_without_text_decoding(tmp_path, science):
    def populate(dataset, np):
        dataset.createDimension("t", 3)
        dataset.createVariable("flux", "f8", ("t",))[:] = [1, 5, 9]
    path = generate(tmp_path, science, populate, format="NETCDF3_CLASSIC")
    payload = path.read_bytes()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    async with PecanClient(transport=transport) as client:
        result = await inspector.inspect_netcdf_output(client, run_id="12", filename="2004.nc", max_bytes=len(payload))
    assert result["ok"]
    assert by_name(result, "flux")["mean"] == 5
    assert result["size_bytes"] == len(payload)
    assert_json(result)


async def test_api_stream_above_download_bound_returns_structured_failure(tmp_path, science):
    def populate(dataset, np):
        dataset.createDimension("t", 3)
        dataset.createVariable("flux", "f8", ("t",))[:] = [1, 5, 9]
    path = generate(tmp_path, science, populate)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=path.read_bytes()))
    async with PecanClient(transport=transport) as client:
        result = await inspector.inspect_netcdf_output(client, run_id="12", filename="2004.nc", max_bytes=32)
    assert not result["ok"]
    assert "variables" not in result
    assert_json(result)


@pytest.mark.parametrize("arguments", [{}, {"run_id": "1"}, {"filename": "year.nc"}, {"file_path": "selected.nc", "run_id": "1", "filename": "year.nc"}, {"run_id": "1", "filename": "../private.nc"}, {"run_id": "secret-id", "filename": "year.nc"}])
async def test_invalid_sources_do_not_read_any_api_output(arguments):
    client = SimpleNamespace(read_run_output_bytes=AsyncMock())
    result = await inspector.inspect_netcdf_output(client, **arguments)
    assert not result["ok"]
    assert result["error"]["code"] == "invalid_source"
    client.read_run_output_bytes.assert_not_called()
    assert "private" not in json.dumps(result)
    assert "secret-id" not in json.dumps(result)


@pytest.mark.parametrize("max_bytes", [0, -1, True, 1.5, "100"])
async def test_invalid_download_bounds_are_rejected_before_read(max_bytes):
    client = SimpleNamespace(read_run_output_bytes=AsyncMock())
    result = await inspector.inspect_netcdf_output(client, run_id="1", filename="year.nc", max_bytes=max_bytes)
    assert result["error"]["code"] == "invalid_max_bytes"
    client.read_run_output_bytes.assert_not_called()


async def test_local_sources_reject_oversize_and_nonregular_files(tmp_path, science):
    path = tmp_path / "private-file.nc"
    path.write_bytes(b"x" * 65)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path), max_bytes=64)
    assert result["error"]["code"] == "file_too_large"
    for source in (tmp_path, tmp_path / "absent-private.nc"):
        result = await inspector.inspect_netcdf_output(None, file_path=str(source))
        assert not result["ok"]
        assert str(tmp_path) not in json.dumps(result)
        assert "private" not in json.dumps(result)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.nc"
        os.mkfifo(fifo)
        result = await inspector.inspect_netcdf_output(None, file_path=str(fifo))
        assert not result["ok"]
        assert result["error"]["code"] == "invalid_source"


@pytest.mark.parametrize("payload", [b"", b"not a dataset: private backend detail", b"CDF\x01\x00\x00\x00\x00", b"\x89HDF\r\n\x1a\n"])
async def test_malformed_or_truncated_magic_is_rejected_before_native_backend(tmp_path, science, monkeypatch, payload):
    path = tmp_path / "private-source.nc"
    path.write_bytes(payload)
    netcdf, np = science
    backend = SimpleNamespace(Dataset=lambda *args, **kwargs: pytest.fail("Native backend must not receive a truncated header"))
    monkeypatch.setattr(inspector, "_load_dependencies", lambda: (backend, np, None))
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["error"]["code"] == "invalid_netcdf"
    assert "private" not in json.dumps(result)
    assert str(path) not in json.dumps(result)


async def test_missing_extra_is_actionable_even_when_scientific_packages_are_installed(monkeypatch):
    def absent():
        raise ModuleNotFoundError("private optional-module detail")
    monkeypatch.setattr(inspector, "_load_dependencies", absent)
    client = SimpleNamespace(read_run_output_bytes=AsyncMock())
    result = await inspector.inspect_netcdf_output(client, run_id="1", filename="2004.nc")
    assert result["error"]["code"] == "netcdf_extra_required"
    assert "uv sync --extra netcdf" in result["error"]["message"]
    assert "pecan-mcp[netcdf]" in result["error"]["message"]
    assert "uvx" in result["error"]["message"]
    assert "private" not in result["error"]["message"]
    client.read_run_output_bytes.assert_not_called()


async def test_finite_extreme_values_do_not_overflow_summary_statistics(tmp_path, science):
    def populate(dataset, np):
        dataset.createDimension("t", 2)
        dataset.createVariable("flux", "f8", ("t",))[:] = [1e308, 1e308]
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"]
    variable = by_name(result, "flux")
    assert variable["mean"] == 1e308
    assert variable["median"] == 1e308
    assert_json(result)


@pytest.mark.parametrize("kind", ["external_link", "soft_link", "external_storage", "virtual", "cycle"])
async def test_hdf_references_are_rejected_before_scientific_backend(tmp_path, science, monkeypatch, kind):
    hdf = pytest.importorskip("h5py")
    path = tmp_path / "references.nc"
    with hdf.File(path, "w") as dataset:
        if kind == "external_link":
            dataset["linked"] = hdf.ExternalLink("absent-private.nc", "/data")
        elif kind == "soft_link":
            dataset["linked"] = hdf.SoftLink("/absent-private")
        elif kind == "external_storage":
            dataset.create_dataset("external", shape=(2,), dtype="f8", external=[("absent-private.bin", 0, hdf.h5f.UNLIMITED)])
        elif kind == "virtual":
            layout = hdf.VirtualLayout(shape=(2,), dtype="f8")
            layout[:] = hdf.VirtualSource("absent-private.nc", "data", shape=(2,))
            dataset.create_virtual_dataset("virtual", layout)
        else:
            group = dataset.create_group("child")
            group["cycle"] = group
    _, np = science
    backend = SimpleNamespace(Dataset=lambda *args, **kwargs: pytest.fail("Unsafe HDF references must not reach NetCDF-C"))
    monkeypatch.setattr(inspector, "_load_dependencies", lambda: (backend, np, hdf))
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert not result["ok"]
    assert result["error"]["code"] == "external_reference"
    assert "private" not in json.dumps(result)
    assert str(tmp_path) not in json.dumps(result)


@pytest.mark.parametrize("attribute,value", [("axis", "T"), ("standard_name", "time")])
async def test_non_cf_axis_metadata_still_identifies_time(tmp_path, science, attribute, value):
    def populate(dataset, np):
        dataset.createDimension("t", 2)
        clock = dataset.createVariable("clock", "f8", ("t",))
        clock.setncattr(attribute, value)
        clock.units = "model steps"
        clock[:] = [2, 4]
    path = generate(tmp_path, science, populate)
    result = await inspector.inspect_netcdf_output(None, file_path=str(path))
    assert result["ok"]
    assert result["time_info"]["variable_name"] == "clock"
    assert (result["time_info"]["min"], result["time_info"]["max"]) == (2, 4)
    assert result["time_info"]["decoded_start"] is None
    assert_json(result)
