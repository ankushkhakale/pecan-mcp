"""Read-only NetCDF inspection with optional, lazily imported scientific libraries."""

from __future__ import annotations

import math
import os
import re
import stat
from typing import Any

from .client import PecanAPIError, validate_filename, validate_id

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
MAX_NUMERIC_BYTES = 128 * 1024 * 1024
MAX_ATTRIBUTES = 64
MAX_ATTRIBUTE_CHARS = 512
MAX_NOTES = 32
MAX_VARIABLES = 4096
MAX_GROUPS = 128
_HDF_MAGIC = b"\x89HDF\r\n\x1a\n"
_CF_UNITS = re.compile(r"^\s*(?:days?|hours?|seconds?|minutes?|milliseconds?|microseconds?)\s+since\s+", re.I)
_INSTALL_GUIDANCE = (
    "NetCDF inspection requires the netcdf extra. Run uv sync --extra netcdf, "
    "pip install 'pecan-mcp[netcdf] @ git+https://github.com/ankushkhakale/pecan-mcp.git', or "
    "uvx --from 'pecan-mcp[netcdf] @ git+https://github.com/ankushkhakale/pecan-mcp.git' pecan-mcp."
)


class _InspectionError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message


def _load_dependencies():
    """Keep heavy optional modules out of ordinary MCP startup and tool discovery."""
    import h5py
    import netCDF4
    import numpy

    return netCDF4, numpy, h5py


def _failure(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def _note(notes: list[str], message: str) -> None:
    if message not in notes and len(notes) < MAX_NOTES:
        notes.append(message[:MAX_ATTRIBUTE_CHARS])


def _bounded_value(value: Any, np):
    """Represent attributes as bounded, strict-JSON scalars or short arrays."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")[:MAX_ATTRIBUTE_CHARS]
    if isinstance(value, str):
        return value[:MAX_ATTRIBUTE_CHARS]
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, np.generic):
        return _bounded_value(value.item(), np)
    if isinstance(value, (np.ndarray, list, tuple)):
        flat = np.asanyarray(value).reshape(-1)
        # The representation, not just each element, has a small fixed budget.
        result = []
        remaining = MAX_ATTRIBUTE_CHARS
        for item in flat[:16]:
            converted = _bounded_value(item, np)
            cost = len(str(converted)) + 2
            if cost > remaining:
                break
            result.append(converted)
            remaining -= cost
        return result
    return str(value)[:MAX_ATTRIBUTE_CHARS]


def _attribute(variable, name: str, np):
    if name not in variable.ncattrs():
        return None
    return _bounded_value(variable.getncattr(name), np)


def _local_bytes(file_path: str, max_bytes: int) -> bytes:
    if not isinstance(file_path, str) or not file_path or "\x00" in file_path:
        raise _InspectionError("invalid_source", "file_path must identify a regular local file.")
    # O_NONBLOCK avoids hanging if a path is replaced by a FIFO between lookup and open.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(file_path, flags)
        with os.fdopen(descriptor, "rb") as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise _InspectionError("invalid_source", "The local source must be a regular file.")
            if metadata.st_size > max_bytes:
                raise _InspectionError("file_too_large", "The local file exceeds max_bytes.")
            chunks = []
            count = 0
            while chunk := source.read(min(65536, max_bytes + 1 - count)):
                count += len(chunk)
                if count > max_bytes:
                    raise _InspectionError("file_too_large", "The local file exceeds max_bytes.")
                chunks.append(chunk)
            data = b"".join(chunks)
    except _InspectionError:
        raise
    except (OSError, ValueError):
        raise _InspectionError("source_unavailable", "The local source could not be read as a regular file.") from None
    return data


def _check_header(data: bytes) -> None:
    if data[:4] in {b"CDF\x01", b"CDF\x02", b"CDF\x05"}:
        minimum = 48 if data[3] == 5 else 32
        if len(data) >= minimum:
            return
    elif data.startswith(_HDF_MAGIC) and len(data) >= 96:
        return
    else:
        # HDF5 also permits a user block preceding its signature.
        offset = 512
        while offset + 96 <= len(data):
            if data[offset:offset + 8] == _HDF_MAGIC:
                return
            offset *= 2
    raise _InspectionError("invalid_netcdf", "The source is not a supported NetCDF file or has a truncated header.")


def _check_hdf_references(data: bytes, hdf) -> None:
    """Preflight link/storage metadata without opening any referenced files.

    netCDF-C follows links while discovering variables. h5py is used only for
    this memory-only safety check, not for scientific values or CF decoding.
    """
    if data.startswith(b"CDF"):
        return
    from io import BytesIO

    with hdf.File(BytesIO(data), "r") as source:
        pending = [source]
        visited = set()
        groups = 0
        objects = 0
        while pending:
            group = pending.pop()
            address = hdf.h5o.get_info(group.id).addr
            if address in visited:
                raise _InspectionError("external_reference", "HDF5 group aliases or cycles are not inspected.")
            visited.add(address)
            groups += 1
            if groups > MAX_GROUPS:
                raise _InspectionError("inspection_limit", "The HDF5 source exceeds the group inspection limit.")
            for name in group:
                objects += 1
                if objects > MAX_VARIABLES + MAX_GROUPS:
                    raise _InspectionError("inspection_limit", "The HDF5 source exceeds the object inspection limit.")
                link = group.get(name, getlink=True)
                if not isinstance(link, hdf.HardLink):
                    raise _InspectionError("external_reference", "HDF5 symbolic or external links are not inspected.")
                item = group[name]
                if isinstance(item, hdf.Group):
                    pending.append(item)
                elif isinstance(item, hdf.Dataset) and (item.is_virtual or item.external):
                    raise _InspectionError("external_reference", "External HDF5 dataset storage and virtual datasets are not inspected.")



def _number(value):
    value = value.item() if hasattr(value, "item") else value
    if isinstance(value, int):
        return value
    value = float(value)
    return value if math.isfinite(value) else None


def _stats(variable, np) -> dict:
    result = {
        "count": math.prod(variable.shape), "finite_count": None,
        "nan_count": None, "inf_count": None, "zero_fraction": None,
        "min": None, "mean": None, "median": None, "max": None,
        "is_constant": None,
    }
    values = np.ma.asarray(variable[...])
    raw = np.ma.getdata(values).reshape(-1)
    mask = np.ma.getmaskarray(values).reshape(-1)
    missing = mask | np.isnan(raw)
    infinite = ~mask & np.isinf(raw)
    finite = raw[~(missing | infinite)]
    result["nan_count"] = int(np.count_nonzero(missing))
    result["inf_count"] = int(np.count_nonzero(infinite))
    result["finite_count"] = int(finite.size)
    if not finite.size:
        return result
    low, high = finite.min(), finite.max()
    result.update({
        "min": _number(low), "max": _number(high),
        "zero_fraction": float(np.count_nonzero(finite == 0) / finite.size),
        "is_constant": bool(low == high),
    })
    # Scaling prevents finite, very large values from overflowing a sum or mean.
    magnitude = max(abs(float(low)), abs(float(high)))
    result["mean"] = 0.0 if magnitude == 0 else _number(np.mean(finite / magnitude) * magnitude)
    midpoint = finite.size // 2
    finite.partition((midpoint - 1, midpoint) if finite.size % 2 == 0 else midpoint)
    if finite.size % 2:
        result["median"] = _number(finite[midpoint])
    else:
        left, right = float(finite[midpoint - 1]), float(finite[midpoint])
        result["median"] = left + (right - left) / 2 if (left >= 0) == (right >= 0) else left / 2 + right / 2
    return result


def _is_time(name: str, variable, np) -> bool:
    units = _attribute(variable, "units", np)
    axis = _attribute(variable, "axis", np)
    standard_name = _attribute(variable, "standard_name", np)
    return (
        name.rsplit("/", 1)[-1].lower() == "time"
        or isinstance(axis, str) and axis.upper() == "T"
        or standard_name == "time"
        or isinstance(units, str) and bool(_CF_UNITS.match(units))
    )


def _time_info(name: str, variable, stats: dict, netcdf, np, notes: list[str]) -> dict:
    units = _attribute(variable, "units", np)
    calendar = _attribute(variable, "calendar", np) or "standard"
    result = {
        "variable_name": name, "units": units, "calendar": calendar,
        "count": stats["count"], "min": stats["min"], "max": stats["max"],
        "decoded_start": None, "decoded_end": None,
    }
    if stats["min"] is None:
        return result
    if not isinstance(units, str) or not _CF_UNITS.match(units):
        _note(notes, "Time values could not be decoded because CF '<unit> since <epoch>' units are absent or invalid.")
        return result
    try:
        dates = netcdf.num2date([stats["min"], stats["max"]], units=units, calendar=calendar)
        result["decoded_start"] = dates[0].isoformat()
        result["decoded_end"] = dates[1].isoformat()
    except Exception:
        _note(notes, "Time values could not be decoded because the CF units, calendar, or numeric range are invalid.")
    return result


def _inspect(data: bytes, netcdf, np, hdf) -> dict:
    _check_header(data)
    _check_hdf_references(data, hdf)
    notes = [
        "zero_fraction uses finite, unmasked values as its denominator. Masked fill values count toward nan_count.",
        f"Decoded numeric data is limited to {MAX_NUMERIC_BYTES} bytes across all variables. Variable-length and nonnumeric values have metadata only.",
        f"Attributes are limited to {MAX_ATTRIBUTES} per group and {MAX_ATTRIBUTE_CHARS} characters per value. Notes are capped at {MAX_NOTES}.",
        "Global all_zeros and constant_flatline flags exclude scalar and coordinate variables.",
    ]
    with netcdf.Dataset("in-memory.nc", mode="r", memory=data) as dataset:
        dimensions = {}
        attributes = {}
        entries = []
        groups = [("", dataset)]
        group_count = 0
        decoded_bytes = 0
        while groups:
            prefix, group = groups.pop()
            group_count += 1
            if group_count > MAX_GROUPS:
                raise _InspectionError("inspection_limit", f"The dataset exceeds the {MAX_GROUPS}-group inspection limit.")
            for name, dimension in group.dimensions.items():
                dimensions[prefix + name] = len(dimension)
            if len(dimensions) > MAX_VARIABLES:
                raise _InspectionError("inspection_limit", f"The dataset exceeds the {MAX_VARIABLES}-dimension inspection limit.")
            names = group.ncattrs()
            for name in names[:MAX_ATTRIBUTES]:
                attributes[prefix + name] = _bounded_value(group.getncattr(name), np)
            if len(names) > MAX_ATTRIBUTES:
                _note(notes, "Additional global attributes were omitted at the per-group attribute limit.")
            for name, variable in group.variables.items():
                qualified = prefix + name
                try:
                    dtype = np.dtype(variable.dtype) if isinstance(variable.datatype, np.dtype) else np.dtype("O")
                except TypeError:
                    dtype = np.dtype("O")
                if dtype.kind in "biuf":
                    # Auto-scaling can promote packed integers to float64.
                    decoded_bytes += math.prod(variable.shape) * max(8, dtype.itemsize)
                    if decoded_bytes > MAX_NUMERIC_BYTES:
                        raise _InspectionError("inspection_limit", f"Decoded numeric arrays exceed the {MAX_NUMERIC_BYTES}-byte inspection limit. No partial statistics are returned.")
                entries.append((qualified, variable, dtype))
                if len(entries) > MAX_VARIABLES:
                    raise _InspectionError("inspection_limit", f"The dataset exceeds the {MAX_VARIABLES}-variable inspection limit.")
            groups.extend((prefix + name + "/", child) for name, child in group.groups.items())
        variables = []
        time_info = None
        flags = {"contains_nan": False, "contains_inf": False, "all_zeros": False, "constant_flatline": False, "empty_time_axis": False}
        for name, variable, dtype in entries:
            stats = _stats(variable, np) if dtype.kind in "biuf" else {
                "count": math.prod(variable.shape), "finite_count": None,
                "nan_count": None, "inf_count": None, "zero_fraction": None,
                "min": None, "mean": None, "median": None, "max": None, "is_constant": None,
            }
            record = {
                "name": name, "shape": list(variable.shape),
                "units": _attribute(variable, "units", np),
                "long_name": _attribute(variable, "long_name", np), **stats,
            }
            variables.append(record)
            is_time = _is_time(name, variable, np)
            if is_time:
                if time_info is None:
                    time_info = _time_info(name, variable, stats, netcdf, np, notes)
                else:
                    _note(notes, "Multiple time variables were found. time_info describes the first one, and all variables retain numeric statistics.")
                flags["empty_time_axis"] |= stats["count"] == 0
            flags["contains_nan"] |= bool(stats["nan_count"])
            flags["contains_inf"] |= bool(stats["inf_count"])
            # Scalar and coordinate constants are not evidence of model flatlining.
            basename = name.rsplit("/", 1)[-1]
            axis = _attribute(variable, "axis", np)
            standard_name = _attribute(variable, "standard_name", np)
            coordinate = (
                is_time or variable.dimensions == (basename,)
                or isinstance(axis, str) and axis.upper() in {"X", "Y", "Z"}
                or isinstance(standard_name, str) and standard_name in {
                    "latitude", "longitude", "height", "altitude", "depth",
                    "projection_x_coordinate", "projection_y_coordinate",
                }
            )
            if not coordinate and stats["count"] > 1 and stats["finite_count"]:
                flags["all_zeros"] |= stats["zero_fraction"] == 1.0
                flags["constant_flatline"] |= stats["is_constant"] is True and stats["finite_count"] > 1
        return {
            "ok": True, "format": "NetCDF-4" if dataset.data_model.startswith("NETCDF4") else "NetCDF-3",
            "size_bytes": len(data), "dimensions": dimensions,
            "global_attributes": attributes, "time_info": time_info,
            "variables": variables, "sanity_flags": flags, "notes": notes,
        }


async def inspect_netcdf_output(
    client, *, run_id: str | None = None, filename: str | None = None,
    file_path: str | None = None, max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict:
    """Inspect exactly one bounded API output or explicitly selected regular local file."""
    if type(max_bytes) is not int or max_bytes <= 0:
        return _failure("invalid_max_bytes", "max_bytes must be a positive integer.")
    api_source = run_id is not None or filename is not None
    if (file_path is not None and api_source) or (file_path is None and (run_id is None or filename is None)):
        return _failure("invalid_source", "Provide exactly one source: run_id with filename, or file_path.")
    try:
        if api_source:
            try:
                validate_id(run_id)
                validate_filename(filename)
            except ValueError:
                return _failure("invalid_source", "The API source requires a decimal run_id and a safe single filename.")
        try:
            netcdf, np, hdf = _load_dependencies()
        except (ImportError, OSError):
            return _failure("netcdf_extra_required", _INSTALL_GUIDANCE)
        if api_source:
            try:
                data = await client.read_run_output_bytes(run_id, filename, max_bytes=max_bytes)
            except (PecanAPIError, ValueError):
                return _failure("source_unavailable", "The API output could not be read within max_bytes. Check the run, filename, and download limit.")
            if not isinstance(data, bytes):
                return _failure("source_unavailable", "The API output did not provide binary file content.")
            if len(data) > max_bytes:
                return _failure("file_too_large", "The API output exceeds max_bytes.")
        else:
            data = _local_bytes(file_path, max_bytes)
        return _inspect(data, netcdf, np, hdf)
    except _InspectionError as error:
        return _failure(error.code, error.message)
    except MemoryError:
        return _failure("inspection_limit", "The dataset exceeds available inspection memory. No partial statistics are returned.")
    except Exception:
        return _failure("invalid_netcdf", "The source could not be decoded as a supported NetCDF dataset.")
