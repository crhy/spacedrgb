import ctypes
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from spaced_rgb.core import Engine, Target, identity
from spaced_rgb.nvidia_logo import (
    NvApi, enumerate_gpus, illum_apply, find_aura_gpus, aura_apply,
    IFACE_INITIALIZE, IFACE_ENUM_PHYSICAL_GPUS, IFACE_GET_PCI_IDENTIFIERS,
    IFACE_ILLUM_GET_CONTROL, IFACE_ILLUM_SET_CONTROL,
    ZONE_TYPE_RGB, ZONE_TYPE_RGBW, ZONE_TYPE_SINGLE_COLOR,
)


def fake_nvapi(gpus, zone_types, set_log):
    """NvApi backed by Python callables instead of libnvidia-api.so.1."""
    def query(iface):
        if iface == IFACE_INITIALIZE:
            return lambda: 0
        if iface == IFACE_ENUM_PHYSICAL_GPUS:
            def enum(handles, count):
                count._obj.value = len(gpus)
                for index, (handle, _, _) in enumerate(gpus):
                    handles[index] = handle
                return 0
            return enum
        if iface == IFACE_GET_PCI_IDENTIFIERS:
            def pci(handle, device, sub, revision, ext):
                entry = next(g for g in gpus if g[0] == handle)
                device._obj.value, sub._obj.value = entry[1], entry[2]
                revision._obj.value = ext._obj.value = 0
                return 0
            return pci
        if iface == IFACE_ILLUM_GET_CONTROL:
            def get(handle, params):
                types = zone_types[handle]
                params._obj.num_zones = len(types)
                for index, zone_type in enumerate(types):
                    params._obj.zones[index].type = zone_type
                return 0
            return get
        if iface == IFACE_ILLUM_SET_CONTROL:
            def set_control(handle, params):
                set_log.append((handle, params._obj))
                return 0
            return set_control
    return NvApi(query)


class NvidiaIllumination(unittest.TestCase):
    def test_enumerate_gpus_reports_pci_identifiers(self):
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {}, log)
        self.assertEqual(enumerate_gpus(api), [(0x1000, 0x250710DE, 0x895B1043)])

    def test_rgb_zone_static_writes_color_and_brightness(self):
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: [ZONE_TYPE_RGB]}, log)
        illum_apply(api, 0x1000, (0x11, 0x22, 0x33), 100)
        data = log[0][1].zones[0].data
        self.assertEqual([data[0], data[1], data[2], data[3]], [0x11, 0x22, 0x33, 100])

    def test_rgb_zone_off_writes_black(self):
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: [ZONE_TYPE_RGB]}, log)
        illum_apply(api, 0x1000, (0x11, 0x22, 0x33), 100, off=True)
        data = log[0][1].zones[0].data
        self.assertEqual([data[0], data[1], data[2], data[3]], [0, 0, 0, 0])

    def test_rgbw_neutral_color_uses_white_channel(self):
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: [ZONE_TYPE_RGBW]}, log)
        illum_apply(api, 0x1000, (0x80, 0x80, 0x80), 100, treats_rgbw_as_rgb=False)
        data = log[0][1].zones[0].data
        # Near-neutral: RGB zeroed, white carries the level, brightness applied.
        self.assertEqual([data[0], data[1], data[2], data[3], data[4]], [0, 0, 0, 0x80, 100])

    def test_single_color_zone_only_drives_brightness(self):
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: [ZONE_TYPE_SINGLE_COLOR]}, log)
        illum_apply(api, 0x1000, (0x11, 0x22, 0x33), 70)
        self.assertEqual(log[0][1].zones[0].data[0], 70)
        illum_apply(api, 0x1000, (0, 0, 0), 70)
        self.assertEqual(log[1][1].zones[0].data[0], 0)

    def test_gpu_without_zones_is_rejected(self):
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: []}, log)
        with self.assertRaises(RuntimeError):
            illum_apply(api, 0x1000, (0x11, 0x22, 0x33), 100)


class AsusAuraScan(unittest.TestCase):
    def test_magic_match_finds_controller_on_rtx_address(self):
        with patch("spaced_rgb.nvidia_logo.glob.glob", return_value=["/dev/i2c-7"]), \
                patch("spaced_rgb.nvidia_logo.os.open", return_value=42), \
                patch("spaced_rgb.nvidia_logo.os.close"), \
                patch("spaced_rgb.nvidia_logo._smbus_byte",
                      side_effect=lambda fd, addr, reg, write=None:
                      ({0x20: 0x15, 0x21: 0x89}.get(reg, 0) if addr == 0x2A else 0)):
            self.assertEqual(find_aura_gpus(), [("/dev/i2c-7", 0x2A)])

    def test_no_magic_yields_no_controllers(self):
        with patch("spaced_rgb.nvidia_logo.glob.glob", return_value=["/dev/i2c-7"]), \
                patch("spaced_rgb.nvidia_logo.os.open", return_value=42), \
                patch("spaced_rgb.nvidia_logo.os.close"), \
                patch("spaced_rgb.nvidia_logo._smbus_byte", return_value=0x00):
            self.assertEqual(find_aura_gpus(), [])

    def test_aura_apply_writes_rgb_then_static_mode(self):
        writes = []
        with patch("spaced_rgb.nvidia_logo.os.open", return_value=42), \
                patch("spaced_rgb.nvidia_logo.os.close"), \
                patch("spaced_rgb.nvidia_logo._smbus_byte",
                      side_effect=lambda fd, addr, reg, write=None: writes.append((reg, write)) or 0):
            aura_apply("/dev/i2c-7", 0x2A, (0x11, 0x22, 0x33))
        self.assertEqual(writes, [(0x04, 0x11), (0x05, 0x22), (0x06, 0x33), (0x07, 1)])

    def test_aura_off_writes_black_static(self):
        writes = []
        with patch("spaced_rgb.nvidia_logo.os.open", return_value=42), \
                patch("spaced_rgb.nvidia_logo.os.close"), \
                patch("spaced_rgb.nvidia_logo._smbus_byte",
                      side_effect=lambda fd, addr, reg, write=None: writes.append((reg, write)) or 0):
            aura_apply("/dev/i2c-7", 0x2A, (0x11, 0x22, 0x33), off=True)
        self.assertEqual(writes, [(0x04, 0), (0x05, 0), (0x06, 0), (0x07, 1)])


class DiscoveryAndApply(unittest.TestCase):
    def make_openrgb_device(self, name="Test RAM"):
        dev = Mock()
        dev.name = name
        dev.type = SimpleNamespace(name="DRAM")
        dev.metadata = SimpleNamespace(serial="s", location="bus:1")
        dev.modes = [SimpleNamespace(name="Direct", color_mode=1)]
        return dev

    def test_discover_adds_logo_targets_when_openrgb_sees_no_gpu(self):
        engine = Engine()
        engine.client = SimpleNamespace(devices=[])
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: [ZONE_TYPE_RGB]}, log)
        with patch.object(engine, "_connect"), patch.object(engine, "_coolers", return_value=[]), \
                patch("spaced_rgb.nvidia_logo.NvApi.load", return_value=api), \
                patch("spaced_rgb.nvidia_logo.find_aura_gpus", return_value=[("/dev/i2c-7", 0x2A)]):
            targets, warnings = engine.discover()
        names = [t["name"] for t in targets]
        self.assertEqual(names, ["NVIDIA GeForce RTX 3050", "ASUS Aura GPU"])
        self.assertTrue(all(t["kind"] == "Gpu" for t in targets))
        self.assertTrue(all(list(t["effects"]) == ["Static", "Off"] for t in targets))

    def test_discover_skips_logo_when_openrgb_already_lists_geforce_gpu(self):
        engine = Engine()
        gpu = self.make_openrgb_device("ASUS ROG STRIX GeForce RTX 3060 Ti")
        gpu.type = SimpleNamespace(name="GPU")
        engine.client = SimpleNamespace(devices=[gpu])
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: [ZONE_TYPE_RGB]}, log)
        with patch.object(engine, "_connect"), patch.object(engine, "_coolers", return_value=[]), \
                patch("spaced_rgb.nvidia_logo.NvApi.load", return_value=api), \
                patch("spaced_rgb.nvidia_logo.find_aura_gpus", return_value=[("/dev/i2c-7", 0x2A)]):
            targets, _ = engine.discover()
        self.assertEqual([t["name"] for t in targets], ["ASUS ROG STRIX GeForce RTX 3060 Ti"])

    def test_apply_drives_nvidia_illumination_backend(self):
        engine = Engine()
        log = []
        api = fake_nvapi([(0x1000, 0x250710DE, 0x895B1043)], {0x1000: [ZONE_TYPE_RGB]}, log)
        engine.targets["gpu"] = (Target("gpu", "NVIDIA GeForce RTX 3050", "Gpu", ("Static", "Off")),
                                 ("nvidia-illum", (api, 0x1000), None))
        results = engine.apply({"gpu": "Static"}, "#ff0000", 100)
        self.assertTrue(results[0][1])
        self.assertEqual([log[0][1].zones[0].data[i] for i in range(4)], [255, 0, 0, 100])

    def test_apply_drives_aura_backend_off(self):
        engine = Engine()
        engine.targets["gpu"] = (Target("gpu", "ASUS Aura GPU", "Gpu", ("Static", "Off")),
                                 ("aura-gpu", ("/dev/i2c-7", 0x2A), None))
        with patch("spaced_rgb.nvidia_logo.aura_apply") as aura:
            results = engine.apply({"gpu": "Off"}, "#ff0000", 100)
        self.assertTrue(results[0][1])
        aura.assert_called_once_with("/dev/i2c-7", 0x2A, (255, 0, 0), off=True)


if __name__ == "__main__":
    unittest.main()