import unittest

from catalog.loader import load_catalog
from harness.live.pilot import MODE_ROUTES, SUPPORTED, VARIANT_WORKLOADS
from injector.control import ImageAttestation, Injector, Lane, MemoryControl
from injector.verifier import SLOS, Verifier


class Observations:
    def __init__(self, lane):
        self.lane = lane
        self.windows = []

    def observations(self, lane):
        self.assert_lane(lane)
        return self.windows

    def assert_lane(self, lane):
        if lane != self.lane:
            raise RuntimeError("Wrong fixture lane")

    def add(self, start, end, signals=(), breach=(), invariants=True, generation=None):
        self.windows.append(dict(lane=self.lane.name, start=start, end=end, signals=list(signals),
                                 breached=list(breach), measured=sorted(SLOS), invariants_ok=invariants,
                                 generation=generation))


class InjectorTests(unittest.TestCase):
    def setUp(self):
        self.catalog = load_catalog()
        self.store = MemoryControl()
        self.injector = Injector(self.store, self.catalog)
        self.lane = Lane("lane-01")
        self.other = Lane("lane-02")
        self.image = ImageAttestation("example.invalid/fixture@sha256:" + "a" * 64, True, True)

    def test_all_mechanisms_apply_verify_and_restore(self):
        for fault_id, entry in self.catalog.items():
            with self.subTest(fault=fault_id):
                variants = entry["variants"]
                args = (self.lane, "toy-run", fault_id, variants["conditions"][0], variants["intensity"][0], self.image)
                self.injector.inject(*args)
                revision, profile = self.store.read(self.lane)
                self.assertEqual(profile["profile"], entry["inject"]["profile"])
                self.injector.inject(*args)
                self.assertEqual(self.store.read(self.lane)[0], revision)
                self.assertIsNone(self.store.read(self.other)[1])
                source = Observations(self.lane)
                verifier = Verifier(source)
                spec = entry["verifier"]
                self.assertIsNone(verifier.qualify(self.lane, entry, 0, 60))
                source.add(0, 30, spec["signals"], (spec["slo"],))
                if spec["minimum_episodes"] == 2:
                    self.assertIsNone(verifier.qualify(self.lane, entry, 0, 60))
                    source.add(30, 60)
                    source.add(60, 90, spec["signals"], (spec["slo"],))
                self.assertEqual(verifier.qualify(self.lane, entry, 0, 90), 0)
                with self.assertRaises(RuntimeError):
                    self.injector.restore(self.lane, "other-run")
                self.injector.restore(self.lane, "toy-run")
                self.injector.restore(self.lane, "toy-run")
                self.assertIsNone(self.store.read(self.lane)[1])
                for start in range(90, 390, 30):
                    source.add(start, start + 30)
                self.assertEqual(verifier.healthy_since(self.lane, 90, 390, 300, entry), 390)

    def test_reject_unbounded_parameters_and_unsmoked_image(self):
        with self.assertRaises(ValueError):
            self.injector.inject(self.lane, "run", "C01", "peak", 99999)
        with self.assertRaises(ValueError):
            self.injector.inject(self.lane, "run", "V24", "region-a", 10)
        with self.assertRaises(ValueError):
            Lane("default")

    def test_pilot_variant_workloads_require_smoke_attestation(self):
        gated = {fault for fault in SUPPORTED if self.catalog[fault]["inject"]["requires_image_smoke"]}
        external_proxies = {fault for fault, route in MODE_ROUTES.items() if route.script is None}
        self.assertEqual(gated, set(VARIANT_WORKLOADS) | external_proxies)
        unsmoked_image = ImageAttestation(self.image.image, built=True, healthy_smoke=False)
        for fault in sorted(gated):
            with self.subTest(fault=fault):
                variants = self.catalog[fault]["variants"]
                args = (self.lane, "run", fault, variants["conditions"][0], variants["intensity"][0])
                with self.assertRaisesRegex(ValueError, "Missing image attestation"):
                    self.injector.inject(*args)
                with self.assertRaises(ValueError):
                    self.injector.inject(*args, unsmoked_image)
                self.assertIsNone(self.store.read(self.lane)[1])

    def test_no_recovery_when_data_is_stale_or_continuity_breaks(self):
        source = Observations(self.lane)
        verifier = Verifier(source)
        source.add(0, 180)
        source.add(181, 361)
        self.assertIsNone(verifier.healthy_since(self.lane, 0, 361, 300))
        self.assertEqual(verifier.healthy_since(self.lane, 0, 361, 180), 361)
        self.assertIsNone(verifier.healthy_since(self.lane, 0, 422, 180))

    def test_pilot_verifier_requires_windows_from_the_current_generation(self):
        source = Observations(self.lane)
        verifier = Verifier(source, generation="current")
        mechanism = self.catalog["R10"]
        signals = mechanism["verifier"]["signals"]
        source.add(0, 15, signals, ("shipping",), generation="previous")
        source.add(15, 30, generation="current")
        source.add(30, 45, generation="previous")
        source.add(45, 60, generation="current")
        self.assertIsNone(verifier.qualify(self.lane, mechanism, 0, 60))
        self.assertIsNone(verifier.healthy_since(self.lane, 0, 60, 30))
        source.add(60, 75, signals, ("shipping",), generation="current")
        self.assertEqual(verifier.qualify(self.lane, mechanism, 0, 75), 60)
