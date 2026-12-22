# SPDX-License-Identifier: GPL-3.0-or-later
"""NVIDIA GEFORCE RTX logo control for cards OpenRGB 1.1's PCI lists miss.

OpenRGB detects NVIDIA GPU logos two ways, both gated by hardcoded PCI lists:
NVIDIA Illumination zones through the driver's NvAPI (libnvidia-api.so.1), and
ASUS Aura GPU over SMBus (magic 0x1589 at 0x29/0x2A on the GPU's i2c bus). An
RTX 3050 matches neither list for most vendors, so it never appears. This
adapter uses the same two mechanisms without the list restriction.
"""
from __future__ import annotations

import ctypes
import fcntl
import glob
import os

NVIDIA_VEN = 0x10DE
AURA_MAGIC = 0x1589
AURA_ADDR_GTX = 0x29
AURA_ADDR_RTX = 0x2A
AURA_REG_RED, AURA_REG_GREEN, AURA_REG_BLUE, AURA_REG_MODE = 0x04, 0x05, 0x06, 0x07
AURA_MODE_STATIC = 1

# NvAPI interface IDs, from OpenRGB's dependencies/NVFC/nvapi.cpp.
IFACE_INITIALIZE = 0x0150E828
IFACE_ENUM_PHYSICAL_GPUS = 0xE5AC921F
IFACE_GET_PCI_IDENTIFIERS = 0x2DDFB66E
IFACE_ILLUM_GET_CONTROL = 0x3DBF5764
IFACE_ILLUM_SET_CONTROL = 0x197D065E
# MAKE_NVAPI_VERSION(NV_GPU_CLIENT_ILLUM_ZONE_CONTROL_PARAMS_V1, 1); sizeof is 6476.
ILLUM_PARAMS_VERSION = 72012
ILLUM_MAX_ZONES = 32

ZONE_TYPE_RGB = 1
ZONE_TYPE_COLOR_FIXED = 2
ZONE_TYPE_RGBW = 3
ZONE_TYPE_SINGLE_COLOR = 4
CTRL_MODE_MANUAL_RGB = 0

# Chip -> display name, for the NVIDIA Illumination chips OpenRGB knows.
CHIP_NAMES = {
    0x1E89: "NVIDIA GeForce RTX 2060", 0x1F08: "NVIDIA GeForce RTX 2060",
    0x1F06: "NVIDIA GeForce RTX 2060 SUPER", 0x1F07: "NVIDIA GeForce RTX 2070",
    0x1EC7: "NVIDIA GeForce RTX 2070 SUPER", 0x1E87: "NVIDIA GeForce RTX 2080",
    0x1E81: "NVIDIA GeForce RTX 2080 SUPER", 0x1E04: "NVIDIA GeForce RTX 2080 Ti",
    0x1E02: "NVIDIA TITAN RTX", 0x2507: "NVIDIA GeForce RTX 3050",
    0x2544: "NVIDIA GeForce RTX 3060", 0x2504: "NVIDIA GeForce RTX 3060 LHR",
    0x2487: "NVIDIA GeForce RTX 3060", 0x2489: "NVIDIA GeForce RTX 3060 Ti",
    0x2414: "NVIDIA GeForce RTX 3060 Ti V1 LHR", 0x2482: "NVIDIA GeForce RTX 3070 Ti",
    0x2206: "NVIDIA GeForce RTX 3080", 0x2208: "NVIDIA GeForce RTX 3080 Ti",
    0x2204: "NVIDIA GeForce RTX 3090", 0x2203: "NVIDIA GeForce RTX 3090 Ti",
    0x2882: "NVIDIA GeForce RTX 4060", 0x2786: "NVIDIA GeForce RTX 4070",
    0x2783: "NVIDIA GeForce RTX 4070 SUPER", 0x2704: "NVIDIA GeForce RTX 4080",
    0x2702: "NVIDIA GeForce RTX 4080 SUPER", 0x2684: "NVIDIA GeForce RTX 4090",
    0x2C02: "NVIDIA GeForce RTX 5080", 0x2B85: "NVIDIA GeForce RTX 5090",
}


class _ZoneControl(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("ctrl_mode", ctypes.c_uint32),
                ("data", ctypes.c_ubyte * 128), ("rsvd", ctypes.c_ubyte * 64)]


class _IllumParams(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("flags", ctypes.c_uint32),
                ("num_zones", ctypes.c_uint32), ("rsvd", ctypes.c_ubyte * 64),
                ("zones", _ZoneControl * ILLUM_MAX_ZONES)]


_NVAPI_SIGNATURES = {
    IFACE_INITIALIZE: (ctypes.c_int32, []),
    IFACE_ENUM_PHYSICAL_GPUS: (ctypes.c_int32, [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int32)]),
    IFACE_GET_PCI_IDENTIFIERS: (ctypes.c_int32, [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_uint32)] * 4),
    IFACE_ILLUM_GET_CONTROL: (ctypes.c_int32, [ctypes.c_void_p, ctypes.c_void_p]),
    IFACE_ILLUM_SET_CONTROL: (ctypes.c_int32, [ctypes.c_void_p, ctypes.c_void_p]),
}


class NvApi:
    """Thin ctypes binding to the NVIDIA driver's NvAPI (libnvidia-api.so.1)."""

    def __init__(self, query):
        self.initialize = query(IFACE_INITIALIZE)
        self.enumerate = query(IFACE_ENUM_PHYSICAL_GPUS)
        self.pci = query(IFACE_GET_PCI_IDENTIFIERS)
        self.illum_get = query(IFACE_ILLUM_GET_CONTROL)
        self.illum_set = query(IFACE_ILLUM_SET_CONTROL)

    @classmethod
    def load(cls, path=None):
        try:
            lib = ctypes.CDLL(path or "libnvidia-api.so.1")
        except OSError:
            try:
                lib = ctypes.CDLL("libnvidia-api.so")
            except OSError:
                return None
        raw = lib.nvapi_QueryInterface
        raw.restype = ctypes.c_void_p
        raw.argtypes = [ctypes.c_uint32]

        def query(iface):
            address = raw(iface)
            if not address:
                raise RuntimeError("NVIDIA driver NvAPI is missing an interface")
            restype, argtypes = _NVAPI_SIGNATURES[iface]
            return ctypes.CFUNCTYPE(restype, *argtypes)(address)

        api = cls(query)
        if api.initialize() != 0:
            return None
        return api


def enumerate_gpus(api):
    """Return (handle, device_id, sub_system_id) for each physical NVIDIA GPU."""
    handles = (ctypes.c_void_p * 64)()
    count = ctypes.c_int32()
    if api.enumerate(handles, ctypes.byref(count)) != 0:
        return []
    gpus = []
    for index in range(count.value):
        device, sub, revision, ext = (ctypes.c_uint32() for _ in range(4))
        if api.pci(handles[index], ctypes.byref(device), ctypes.byref(sub),
                   ctypes.byref(revision), ctypes.byref(ext)) == 0:
            gpus.append((handles[index], device.value, sub.value))
    return gpus


def illum_zones(api, handle):
    """Refresh and return (zone_types, params) via Illum GetControl, or None."""
    params = _IllumParams()
    params.version = ILLUM_PARAMS_VERSION
    params.flags = 0
    if api.illum_get(handle, ctypes.byref(params)) != 0:
        return None
    return [params.zones[z].type for z in range(params.num_zones)], params


def _set_zone_rgb(data, color, brightness, off):
    data[0] = 0 if off else color[0]
    data[1] = 0 if off else color[1]
    data[2] = 0 if off else color[2]
    data[3] = 0 if off else brightness


def _set_zone_rgbw(data, color, brightness, off, treats_rgbw_as_rgb):
    red, green, blue = (0 if off else color[0], 0 if off else color[1], 0 if off else color[2])
    white = 0
    if not off and not treats_rgbw_as_rgb:
        # Mirrors OpenRGB: near-neutral colors drive the white channel only.
        low, high = min(red, green, blue), max(red, green, blue)
        if high - low <= 10:
            red = green = blue = 0
            white = (high + low) // 2
    data[0], data[1], data[2], data[3] = red, green, blue, white
    data[4] = 0 if off else brightness


def illum_apply(api, handle, color, brightness, off=False, treats_rgbw_as_rgb=True):
    """Drive every illumination zone on a GPU to a static color or off."""
    result = illum_zones(api, handle)
    if result is None:
        raise RuntimeError("NVIDIA illumination query failed; rescan devices")
    zone_types, params = result
    if not zone_types:
        raise RuntimeError("GPU exposes no illumination zones")
    for index, zone_type in enumerate(zone_types):
        zone = params.zones[index]
        zone.ctrl_mode = CTRL_MODE_MANUAL_RGB
        data = zone.data
        if zone_type == ZONE_TYPE_RGB:
            _set_zone_rgb(data, color, brightness, off)
        elif zone_type == ZONE_TYPE_RGBW:
            _set_zone_rgbw(data, color, brightness, off, treats_rgbw_as_rgb)
        elif zone_type in (ZONE_TYPE_SINGLE_COLOR, ZONE_TYPE_COLOR_FIXED):
            # Only brightness is meaningful; black color means off.
            data[0] = 0 if off or not any(color) else brightness
        else:
            continue
    if api.illum_set(handle, ctypes.byref(params)) != 0:
        raise RuntimeError("NVIDIA illumination command was rejected")


_I2C_SLAVE = 0x0703
_I2C_SMBUS = 0x0720
_I2C_SMBUS_READ = 1
_I2C_SMBUS_BYTE_DATA = 1


class _SmbusData(ctypes.Structure):
    _fields_ = [("read_write", ctypes.c_ubyte), ("command", ctypes.c_ubyte),
                ("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _smbus_byte(fd, addr, reg, write=None):
    fcntl.ioctl(fd, _I2C_SLAVE, addr)
    word = ctypes.c_uint16(0 if write is None else write)
    data = _SmbusData(1 if write is None else 0, reg, _I2C_SMBUS_BYTE_DATA, ctypes.addressof(word))
    fcntl.ioctl(fd, _I2C_SMBUS, data)
    return word.value & 0xFF


def find_aura_gpus():
    """Return (bus_path, address) for ASUS Aura GPU controllers on i2c buses."""
    found = []
    buses = sorted(glob.glob("/dev/i2c-*"), key=lambda p: int(p.rsplit("-", 1)[1]))
    for path in buses:
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        try:
            for addr in (AURA_ADDR_GTX, AURA_ADDR_RTX):
                try:
                    high = _smbus_byte(fd, addr, 0x20)
                    low = _smbus_byte(fd, addr, 0x21)
                except OSError:
                    continue
                if (high << 8) + low == AURA_MAGIC:
                    found.append((path, addr))
                    break
        finally:
            os.close(fd)
    return found


def aura_apply(path, addr, color, off=False):
    """Drive an ASUS Aura GPU logo to a static color or off (black + static)."""
    fd = os.open(path, os.O_RDWR)
    try:
        red, green, blue = (0, 0, 0) if off else color
        _smbus_byte(fd, addr, AURA_REG_RED, red)
        _smbus_byte(fd, addr, AURA_REG_GREEN, green)
        _smbus_byte(fd, addr, AURA_REG_BLUE, blue)
        _smbus_byte(fd, addr, AURA_REG_MODE, AURA_MODE_STATIC)
    finally:
        os.close(fd)