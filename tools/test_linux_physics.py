from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from linux.physics import PhysicsSettings, PointerMotion, RigidBody, STEP, dot, load_shapes, rotation


class PhysicsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shapes = load_shapes(Path(__file__).resolve().parents[1]/'assets/macos-resources')
        cls.shape = cls.shapes['upright']

    def test_saved_settings_default_off_and_bound_parameters(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)/'physics.json'
            self.assertFalse(PhysicsSettings.load(path).enabled)
            path.write_text(json.dumps({'enabled': True, 'gravity': 5000, 'restitution': .7, 'friction': True}))
            settings = PhysicsSettings.load(path)
            self.assertTrue(settings.enabled)
            self.assertEqual((settings.gravity, settings.restitution, settings.friction), (2400, .7, .5))

    def test_pointer_speed_disappears_after_holding_still(self):
        motion = PointerMotion(0j, 1)
        motion.record(25+3j, 1.02)
        motion.record(60+3j, 1.04)
        self.assertGreater(motion.velocity(1.045).real, 1000)
        motion.record(60+3j, 1.12)
        self.assertEqual(motion.velocity(1.12), 0)

    def test_panel_edges_rebound_and_compress_within_work_area(self):
        arena = (0, 30, 900, 632)
        settings = replace(PhysicsSettings(), gravity=0, restitution=.7)
        for center, speed, normal in ((450+115j, -900j, 1j), (450+547j, 900j, -1j), (800+330j, 900, -1)):
            with self.subTest(normal=normal):
                body = RigidBody(center, self.shape, 1)
                body.velocity = speed
                compression = 0
                bounced = False
                for _ in range(60):
                    body.step(arena, settings)
                    vertices = [body.center+vertex*rotation(body.angle) for vertex in self.shape.vertices]
                    self.assertGreaterEqual(min(v.imag for v in vertices), arena[1]-1e-7)
                    self.assertLessEqual(max(v.imag for v in vertices), arena[3]+1e-7)
                    if body.impact and body.impact.normal == normal:
                        compression = max(compression, body.impact.compression)
                        bounced |= dot(body.velocity, normal) > 50
                self.assertTrue(bounced)
                self.assertGreater(compression, .05)

    def test_upright_hop_lands_and_grabbing_cancels_it(self):
        settings = PhysicsSettings()
        arena = (0, 30, 900, 632)
        body = RigidBody(430+552j, self.shape, 1)
        body.angle = .62
        body.start_hop(arena, settings.gravity)
        while body.hop and body.hop.elapsed < body.hop.ascent+STEP:
            body.step(arena, settings)
        self.assertEqual(body.angle, 0)
        for _ in range(400):
            if body.hop is None:
                break
            body.step(arena, settings)
        self.assertIsNone(body.hop)
        self.assertTrue(body.asleep)
        self.assertAlmostEqual(body.center.imag+max(v.imag for v in self.shape.vertices), arena[3])
        body.start_hop(arena, settings.gravity)
        body.grip(body.center)
        self.assertIsNone(body.hop)
        self.assertEqual(body.grab, 0j)

    def test_tap_and_pose_changes_keep_the_corrected_body_on_the_floor(self):
        settings = PhysicsSettings()
        arena = (0, 30, 900, 632)
        body = RigidBody(430+552j, self.shape, 1)
        body.angle = .62
        body.start_hop(arena, settings.gravity)
        for _ in range(400):
            if body.hop is None:
                break
            body.step(arena, settings)
        self.assertIsNone(body.hop)

        body.grip(body.center)
        body.release(0j)
        self.assertTrue(body.asleep)
        for pose in ('flat', 'upright', 'lyingDown', 'asleep', 'crouched', 'upright'):
            with self.subTest(pose=pose):
                body.change_shape(self.shapes[pose], arena)
                body.advance(.4, arena, settings)
                self.assertTrue(body.asleep)
                self.assertEqual((body.angle, body.velocity), (0, 0j))
                self.assertAlmostEqual(body.center.imag+max(v.imag for v in body.shape.vertices), arena[3])

        body.grip(body.center)
        body.release(900+0j)
        self.assertFalse(body.asleep)
        self.assertGreater(body.velocity.real, 800)
