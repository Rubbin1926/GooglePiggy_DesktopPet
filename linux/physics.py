"""Mouse-driven rigid body based on the upstream Mac solver and sprite outlines."""

import cmath
from dataclasses import dataclass
import math

from linux.paths import read_json

ART_ANCHOR = 410 + 570j
STEP = 1 / 180
HIDE_SPEED = 180
CONTROLS = (
    ('gravity', '重力 g', 2400, 0, ' 点/秒²'),
    ('restitution', '弹性系数', 1, 2, ''),
    ('friction', '地面摩擦系数', 1, 2, ''),
    ('rolling_resistance', '滚动阻力', .3, 2, ''),
    ('grip_damping', '抓点转动阻尼', 26, 2, ' 秒⁻¹'),
)


@dataclass(frozen=True)
class PhysicsSettings:
    enabled: bool = False
    gravity: float = 850
    restitution: float = .55
    friction: float = .50
    rolling_resistance: float = .08
    grip_damping: float = 12

    @classmethod
    def load(cls, path):
        stored = read_json(path)
        if not isinstance(stored, dict):
            return cls()
        values = {}
        for key, _, maximum, _, _ in CONTROLS:
            value = stored.get(key)
            if type(value) is int or type(value) is float and math.isfinite(value):
                values[key] = min(maximum, max(0, value))
        return cls(enabled=stored.get('enabled') is True, **values)


def dot(a, b):
    return (a.conjugate() * b).real


def cross(a, b):
    return (a.conjugate() * b).imag


def rotation(angle):
    return cmath.rect(1, angle)


@dataclass(frozen=True)
class FloorSupport:
    angle: float
    height: float
    ends: tuple[int, int]


class CollisionShape:
    def __init__(self, outline):
        # Complex coordinates use Qt's screen axes, with Y increasing downwards.
        self.pivot = complex(*outline['center'])
        self.vertices = tuple(complex(*point) - self.pivot for point in outline['vertices'])
        self.inertia = outline['inertia']
        self.radius = max(map(abs, self.vertices))
        edges = tuple(zip(self.vertices, self.vertices[1:] + self.vertices[:1]))
        winding = sum(cross(a, b) for a, b in edges)
        self.supports = []
        for i, (a, b) in enumerate(edges):
            angle = -cmath.phase(a-b if winding > 0 else b-a)
            turn = rotation(angle)
            first, last = a*turn, b*turn
            if min(first.real, last.real) < -.02 and max(first.real, last.real) > .02:
                height = (first.imag+last.imag)/2
                self.supports.append(FloorSupport(angle, height, (i, (i+1) % len(edges))))

    def floor_support(self, angle):
        return next((support for support in self.supports
                     if abs(math.remainder(support.angle-angle, math.tau)) < .008), None)


def load_shapes(resources):
    outlines = read_json(resources/'physics-shapes.json')
    return {name: CollisionShape(outline) for name, outline in outlines.items()} if isinstance(outlines, dict) else {}


class PointerMotion:
    def __init__(self, point, now):
        self.samples = [(now, point)]

    def record(self, point, now):
        if now <= self.samples[-1][0]:
            return
        self.samples.append((now, point))
        while len(self.samples) > 2 and self.samples[1][0] < now-.12:
            self.samples.pop(0)

    def velocity(self, now):
        # Ignore stationary reports and let an intentional hold cancel a throw.
        segments = []
        previous_time, previous_point = self.samples[0]
        for when, point in self.samples[1:]:
            if abs(point-previous_point) >= .5:
                segments.append((when, when-previous_time, point-previous_point))
                previous_time, previous_point = when, point
        if not segments or now-segments[-1][0] >= .065:
            return 0j
        cutoff = segments[-1][0]-.032
        delta, duration = 0j, 0
        for when, span, displacement in segments:
            if when > cutoff:
                span = min(.032, max(.004, span))
                overlap = min(span, when-cutoff)
                delta += displacement * (overlap/span)
                duration += overlap
        speed = delta / max(duration, .004)
        return speed * min(1, 3800/max(1, abs(speed)))


@dataclass
class Impact:
    arm: complex
    normal: complex
    speed: float
    restitution: float
    age: float = 0

    @property
    def compression(self):
        peak = (.20+.16*(self.restitution-.55)) * min(1, self.speed*.000215/.15)
        if self.age < .018:
            return peak * (.78+.22*self.age/.018)
        return peak * max(0, (.14-self.age)/.122)**2


@dataclass
class Contact:
    arm: complex
    normal: complex
    bounce: float
    floor: bool
    normal_impulse: float = 0
    friction_impulse: float = 0


@dataclass
class UprightHop:
    launch: complex
    angle: float
    rise: float
    gravity: float
    ascent: float
    elapsed: float = 0


class RigidBody:
    def __init__(self, center, shape, scale):
        self.center, self.shape, self.scale = center, shape, scale
        self.velocity, self.angle, self.angular_velocity = 0j, 0., 0.
        self.grab = self.hop = self.impact = None
        self.resting_time = 0.
        self.is_standing_upright = False
        self.touching_walls = set()
        self.accumulator = 0.

    @property
    def asleep(self):
        return self.resting_time >= .35

    @property
    def can_hop(self):
        return self.hop is None and abs(self.velocity) <= 12 and abs(self.angular_velocity) <= .16

    @property
    def anchor_offset(self):
        return (self.shape.pivot-ART_ANCHOR)*self.scale

    def wake(self):
        self.resting_time = 0
        self.is_standing_upright = False

    def grip(self, point):
        self.grab = (point-self.center)*rotation(-self.angle)
        self.hop = self.impact = None
        self.velocity, self.angular_velocity = 0j, 0
        if not self.asleep:
            self.wake()

    def release(self, speed):
        if self.grab is not None:
            if not self.asleep or speed:
                arm = self.grab*rotation(self.angle)
                self.drive_point(arm, speed, 0)
                self.wake()
            self.grab = None

    def stand_on_floor(self, arena):
        left, _, right, bottom = arena
        x_min = left-min(v.real for v in self.shape.vertices)*self.scale
        x_max = right-max(v.real for v in self.shape.vertices)*self.scale
        floor = bottom-max(v.imag for v in self.shape.vertices)*self.scale
        self.center = complex(max(x_min, min(x_max, self.center.real)), floor)

    def change_shape(self, shape, arena):
        if shape is self.shape:
            return
        shift = (shape.pivot-self.shape.pivot)*self.scale
        self.center += shift*rotation(self.angle)
        if self.grab is not None:
            self.grab -= shift
        self.shape = shape
        if self.is_standing_upright:
            self.stand_on_floor(arena)
        else:
            self.wake()

    def start_hop(self, arena, gravity):
        angle = math.remainder(self.angle, math.tau)
        reach = max((v * rotation(angle*(1-step/16))).imag
                    for step in range(17) for v in self.shape.vertices) * self.scale
        rise = max(min(24, max(12, 15*self.scale)), self.center.imag - arena[3] + reach + 5)
        gravity = gravity or PhysicsSettings.gravity
        self.hop = UprightHop(self.center, angle, rise, gravity, math.sqrt(2*rise/gravity))
        self.grab = self.impact = None
        self.velocity, self.angular_velocity = 0j, 0
        self.wake()

    def hop_step(self, arena):
        hop = self.hop
        hop.elapsed += STEP
        descent = hop.elapsed-hop.ascent
        progress = min(1, hop.elapsed/(hop.ascent*.92))
        self.angle = hop.angle*(1-progress**2*(3-2*progress))
        turn = rotation(self.angle)*self.scale
        vertices = [v*turn for v in self.shape.vertices]
        left, top, right, bottom = arena
        x_min = left-min(v.real for v in vertices)
        x_max = right-max(v.real for v in vertices)
        ceiling = top-min(v.imag for v in vertices)
        floor = bottom-max(v.imag for v in vertices)
        y = hop.launch.imag-hop.rise+hop.gravity*descent**2/2
        self.center = complex(max(x_min, min(x_max, hop.launch.real)), max(ceiling, min(floor, y)))
        self.velocity = complex(0, hop.gravity*descent)
        if descent >= 0 and y >= floor:
            self.velocity, self.angle, self.angular_velocity = 0j, 0, 0
            self.resting_time, self.hop = .35, None
            self.is_standing_upright = True

    def advance(self, elapsed, arena, settings, target=None, target_speed=0j):
        self.accumulator += min(.05, max(0, elapsed))
        while self.accumulator >= STEP:
            self.accumulator -= STEP
            self.step(arena, settings, target, target_speed)

    def step(self, arena, settings, target=None, target_speed=0j):
        if self.impact:
            self.impact.age += STEP
            if self.impact.age >= .14:
                self.impact = None
        if self.hop is not None:
            self.hop_step(arena)
            return
        if self.asleep and target is None:
            return

        self.velocity += complex(0, settings.gravity*STEP)
        if self.grab is not None and target is not None:
            arm = self.grab*rotation(self.angle)
            self.angular_velocity *= math.exp(-settings.grip_damping*STEP)
            error = target-self.center-arm
            stiffness, damping = 2600, 85
            softness = 1/(STEP*(damping+stiffness*STEP))
            self.drive_point(arm, target_speed+error*(stiffness/(damping+stiffness*STEP)), softness)
        self.center += self.velocity*STEP
        self.angle = math.remainder(self.angle+self.angular_velocity*STEP, math.tau)
        if self.grab is not None:
            # Allow the existing slow drag gesture to reach the physical edge past a panel.
            self.touching_walls.clear()
            return

        turn = rotation(self.angle)*self.scale
        vertices = [vertex*turn for vertex in self.shape.vertices]
        support = self.shape.floor_support(self.angle)
        contacts = self.wall_contacts(arena, vertices, settings, support)
        for _ in range(8):
            for contact in contacts:
                self.solve_contact(contact, settings.friction if contact.floor else .15)
        floor_impulse = sum(contact.normal_impulse for contact in contacts if contact.floor)
        self.angular_velocity *= math.exp(-settings.rolling_resistance*floor_impulse/(self.shape.radius*self.scale))
        if abs(self.velocity) < 3 and abs(self.angular_velocity) < .09:
            if settings.gravity == 0 or floor_impulse > 0 and (
                    support is not None or any(c.normal.real and c.normal_impulse > .02*floor_impulse for c in contacts)):
                self.resting_time += STEP
                if self.asleep:
                    self.velocity, self.angular_velocity = 0j, 0
                return
        self.wake()

    def wall_contacts(self, arena, vertices, settings, support):
        left, top, right, bottom = arena
        walls = ((1, left), (-1, -right), (1j, top), (-1j, -bottom))
        previous = self.touching_walls
        self.touching_walls = set()
        contacts = []
        for normal, offset in walls:
            extent = min(dot(vertex, normal) for vertex in vertices)
            penetration = offset-dot(self.center, normal)-extent
            if penetration < -.15:
                continue
            touching = normal in previous
            if penetration >= 0 or touching:
                self.touching_walls.add(normal)
            self.center += normal*max(0, penetration)
            floor = normal == -1j
            if floor and support and abs(self.velocity) < 20 and abs(self.angular_velocity) < 1.2:
                arms = [vertices[i] for i in support.ends]
            else:
                arms = [v for v in vertices if dot(v, normal)-extent < 1e-7*self.scale]
            for arm in arms:
                closing = -dot(self.velocity_at(arm), normal)
                bounce = closing*settings.restitution if not touching and closing > 45 else 0
                strongest = self.impact is None or self.impact.age > 0 or closing > self.impact.speed
                if not touching and penetration >= 0 and closing > 65 and strongest:
                    self.impact = Impact(arm, normal, closing, settings.restitution)
                contacts.append(Contact(arm, normal, bounce, floor))
        return contacts

    @property
    def inverse_inertia(self):
        return 1/(self.shape.inertia*self.scale**2)

    def velocity_at(self, arm):
        return self.velocity + 1j*arm*self.angular_velocity

    def apply_impulse(self, impulse, arm):
        self.velocity += impulse
        self.angular_velocity += cross(arm, impulse)*self.inverse_inertia

    def drive_point(self, arm, target, softness):
        radial = 1j * arm
        inertia = self.inverse_inertia
        xx, yy = 1+softness+radial.real**2*inertia, 1+softness+radial.imag**2*inertia
        xy = radial.real*radial.imag*inertia
        delta = target-self.velocity_at(arm)
        impulse = complex(yy*delta.real-xy*delta.imag, xx*delta.imag-xy*delta.real)/(xx*yy-xy**2)
        self.apply_impulse(impulse, arm)

    def solve_contact(self, contact, friction):
        arm, normal = contact.arm, contact.normal
        change = (contact.bounce-dot(self.velocity_at(arm), normal))/(1+cross(arm, normal)**2*self.inverse_inertia)
        normal_impulse = max(0, contact.normal_impulse+change)
        self.apply_impulse(normal*(normal_impulse-contact.normal_impulse), arm)
        contact.normal_impulse = normal_impulse
        tangent = 1j*normal
        slip = dot(self.velocity_at(arm), tangent)/(1+cross(arm, tangent)**2*self.inverse_inertia)
        limit = friction*normal_impulse
        friction_impulse = min(limit, max(-limit, contact.friction_impulse-slip))
        self.apply_impulse(tangent*(friction_impulse-contact.friction_impulse), arm)
        contact.friction_impulse = friction_impulse
