"""Draw a penguin riding a blue folding step-through e-bike with front suspension."""

import math

import writeragent as wa

GROUP_NAME = "PenguinFoldingEBike"

# Colours and line widths
BLACK, WHITE, GREY, DARK = "#1A1A1A", "#FFFFFF", "#808080", "#2C2C2C"
SILVER, GOLD = "#B0B8C0", "#D4A017"
BLUE, BLUE_DARK = "#1565C0", "#0D47A1"
ORANGE, LED_GREEN, SCREEN_CYAN, HEADLIGHT = "#FF9900", "#00E676", "#4FC3F7", "#FFF59D"


def LINE(color, width):
    return dict(line_color=color, line_width=width)


def FILL(fill, line=BLACK, width=50):
    return dict(fill_color=fill, fill_style="solid", line_color=line, line_width=width)


def RING(color, width):
    return dict(fill_style="none", line_color=color, line_width=width)


def build_wheel_20(prefix, cx, cy, hub_motor=False):
    """Return shapes for a chunky 20-inch knobby e-bike wheel."""
    shapes = []
    # Spokes (behind tire and hub)
    spoke_r = 1310
    for idx in range(4):
        ang = idx * math.pi / 4
        dx, dy = int(spoke_r * math.cos(ang)), int(spoke_r * math.sin(ang))
        shapes.append((f"{prefix}Spoke{idx}", "line",
                       cx - dx, cy - dy, 2 * dx, 2 * dy, LINE(SILVER, 35)))

    # Knobby tread lugs around the outer circumference
    tread_r = 1680
    knob_d = 190
    for idx in range(18):
        ang = 2 * math.pi * idx / 18
        kx = int(cx + tread_r * math.cos(ang) - knob_d / 2)
        ky = int(cy + tread_r * math.sin(ang) - knob_d / 2)
        shapes.append((f"{prefix}Knob{idx}", "ellipse",
                       kx, ky, knob_d, knob_d, FILL(BLACK, BLACK, 10)))

    # Chunky 20" tire + silver rim + disc rotor + hub (or rear hub motor)
    tire_r, rim_r, rotor_r = 1520, 1310, 420
    shapes.extend([
        (f"{prefix}Tire",  "ellipse", cx - tire_r,  cy - tire_r,  2 * tire_r,  2 * tire_r,  RING(DARK, 340)),
        (f"{prefix}Rim",   "ellipse", cx - rim_r,   cy - rim_r,   2 * rim_r,   2 * rim_r,   RING(SILVER, 85)),
        (f"{prefix}Rotor", "ellipse", cx - rotor_r, cy - rotor_r, 2 * rotor_r, 2 * rotor_r, RING(SILVER, 90)),
    ])
    if hub_motor:
        # Larger rear electric hub motor casing
        motor_r, core_r = 450, 210
        shapes.extend([
            (f"{prefix}HubMotor", "ellipse", cx - motor_r, cy - motor_r, 2 * motor_r, 2 * motor_r, FILL(DARK, SILVER, 45)),
            (f"{prefix}HubCore",  "ellipse", cx - core_r,  cy - core_r,  2 * core_r,  2 * core_r,  FILL(SILVER, DARK, 30)),
        ])
    else:
        hub_r = 190
        shapes.append((f"{prefix}Hub", "ellipse", cx - hub_r, cy - hub_r, 2 * hub_r, 2 * hub_r, FILL(DARK, BLACK, 30)))
    return shapes


def build_suspension_seatpost():
    """Return shapes for a telescoping suspension seatpost with exposed coil spring."""
    # Runs from seat tube clamp (9600, 9100) up-left to saddle rail (9100, 7550)
    shapes = [
        ("SeatPostLower",   "line", 9600, 9100, -220, -680, LINE(DARK, 170)),
        ("SeatPostUpper",   "line", 9380, 8420, -280, -870, LINE(SILVER, 110)),
        ("SeatPostCollar",  "line", 9280, 8455,  210,  -68, LINE(SILVER, 110)),
    ]
    # Four coil-spring wraps around the stanchion between (9360, 8360) and (9230, 7960)
    for idx in range(4):
        cx = 9345 - idx * 36
        cy = 8310 - idx * 112
        shapes.append((f"SeatSpring{idx}", "line", cx - 95, cy + 30, 190, -60, LINE(GOLD, 65)))
    return shapes


# (label, shape_type, x, y, width, height, style)
# All values in 1/100 mm from the paper corner (origin="page").
# For lines, x,y is the start point and a negative width/height sets the direction.
SHAPES = [
    # ---------------- Ground ----------------
    ("Ground",          "line",       4000, 13000, 13000,     0, LINE(GREY, 50)),

    # ---------------- 20" Knobby Wheels ----------------
    *build_wheel_20("Rear",   7400, 11300, hub_motor=True),
    *build_wheel_20("Front", 13700, 11300, hub_motor=False),

    # ---------------- Blue Step-Through Folding Frame ----------------
    # Disc brake calipers
    ("RearCaliper",     "rectangle",  7540, 10800,   240,   180, FILL(DARK, BLACK, 30)),
    ("FrontCaliper",    "rectangle", 13220, 10820,   240,   180, FILL(DARK, BLACK, 30)),

    # Removable e-bike battery pack tucked behind the seat tube (aligned with seat tube)
    ("BatteryPack",     "round-rectangle", 9320, 9510, 480, 1280,
     dict(rotation_angle=18, **FILL(DARK, BLACK, 40))),
    ("BatteryLED",      "ellipse",    9390,  9720,   100,   100, FILL(LED_GREEN, DARK, 15)),

    # Rear triangle
    ("ChainStay",       "line",       7400, 11300,  2850,  -200, LINE(BLUE, 180)),
    ("SeatStay",        "line",       7400, 11300,  2320, -1850, LINE(BLUE, 160)),
    ("SeatTube",        "line",      10250, 11100,  -650, -2000, LINE(BLUE, 250)),
    ("SeatClamp",       "line",       9480,  9140,   240,   -80, LINE(DARK, 120)),

    # Low step-through main beam (no high top tube) + chunky head tube
    ("StepThruUpper",   "line",      12680,  8850, -1330,  1800, LINE(BLUE, 340)),
    ("StepThruLower",   "line",      11350, 10650, -1100,   450, LINE(BLUE, 340)),
    ("StepThruAccent",  "line",      12560,  9010, -1080,  1460, LINE(BLUE_DARK, 70)),
    ("HeadTube",        "line",      12550,  8250,   250,   900, LINE(BLUE, 280)),

    # Frame folding hinge & quick-release latch
    ("FrameHingeBody",  "rectangle", 11210, 10370,   280,   540, FILL(DARK, BLACK, 35)),
    ("FrameHingeSeam",  "line",      11350, 10370,     0,   540, LINE(SILVER, 45)),
    ("FrameHingeLatch", "line",      11380, 10540,   260,   160, LINE(SILVER, 90)),

    # Front telescoping suspension fork (gold stanchions + dark lowers)
    ("ForkCrown",       "line",      12640,  9200,   320,  -120, LINE(DARK, 220)),
    ("ForkStanchion",   "line",      12800,  9150,   380,   905, LINE(GOLD, 150)),
    ("ForkLower",       "line",      13180, 10055,   520,  1245, LINE(DARK, 240)),
    ("ForkSeal",        "line",      13050, 10105,   260,  -100, LINE(BLACK, 110)),

    # Front LED headlight
    ("HeadlightBody",   "rectangle", 12920,  8760,   320,   240, FILL(DARK, BLACK, 30)),
    ("HeadlightLens",   "ellipse",   13180,  8780,   120,   200, FILL(HEADLIGHT, DARK, 20)),

    # Tall folding handlebar stem mast + cockpit + e-bike LCD display
    ("StemMast",        "line",      12550,  8250,  -130, -1750, LINE(DARK, 160)),
    ("StemFoldHinge",   "rectangle", 12410,  7960,   260,   260, FILL(SILVER, DARK, 35)),
    ("StemCollar",      "line",      12380,  7380,   210,   -15, LINE(SILVER, 110)),
    ("Handlebar",       "line",      12420,  6500,  -470,   -80, LINE(DARK, 140)),
    ("Grip",            "line",      12340,  6485,  -390,   -65, LINE(BLACK, 210)),
    ("DisplayBody",     "rectangle", 12440,  6240,   360,   240, FILL(DARK, BLACK, 30)),
    ("DisplayScreen",   "rectangle", 12490,  6285,   260,   150, FILL(SCREEN_CYAN, DARK, 15)),

    # Suspension seatpost & comfort saddle
    *build_suspension_seatpost(),
    ("Saddle",          "ellipse",    8400,  7280,  1420,   340, FILL(DARK, BLACK, 30)),

    # Drivetrain & pedals
    ("Chainring",       "ellipse",    9870, 10720,   760,   760, FILL(SILVER, DARK, 60)),
    ("CrankFront",      "line",      10250, 11100,   480,   880, LINE(DARK, 140)),
    ("CrankBack",       "line",      10250, 11100,  -480,  -880, LINE(DARK, 140)),
    ("PedalFront",      "rectangle", 10380, 11900,   740,   170, FILL(DARK, BLACK, 35)),
    ("PedalBack",       "rectangle",  9420, 10140,   740,   170, FILL(DARK, BLACK, 35)),

    # ---------------- Penguin ----------------
    ("LegFront",        "line",       9850,  7450,   900,  4300, LINE(ORANGE, 150)),
    ("LegBack",         "line",       9550,  7450,   230,  2540, LINE(ORANGE, 150)),
    ("FootFront",       "ellipse",   10300, 11600,   900,   350, FILL(ORANGE, ORANGE, 30)),
    ("FootBack",        "ellipse",    9340,  9840,   900,   350, FILL(ORANGE, ORANGE, 30)),
    ("Body",            "ellipse",    8100,  3450,  3000,  4200, FILL(BLACK)),
    ("Belly",           "ellipse",    9000,  4150,  1900,  3200, FILL(WHITE, WHITE, 30)),
    ("Head",            "ellipse",    9100,  1950,  2000,  2000, FILL(BLACK)),
    ("EyePatchFront",   "ellipse",   10400,  2450,   600,   600, FILL(WHITE, WHITE, 20)),
    ("EyePatchBack",    "ellipse",    9800,  2500,   500,   500, FILL(WHITE, WHITE, 20)),
    ("PupilFront",      "ellipse",   10650,  2650,   200,   200, FILL(BLACK, BLACK, 10)),
    ("PupilBack",       "ellipse",   10000,  2650,   200,   200, FILL(BLACK, BLACK, 10)),
    # Flipper: angled downward (~22 deg CW) from the penguin's shoulder to the grip
    ("Flipper",         "round-rectangle", 9950, 5785, 2500, 460,
     dict(rotation_angle=338, **FILL(BLACK, BLACK, 30))),
    # Beak: triangle 850 wide x 499 tall, turned 270 degrees so the tip points forward
    ("Beak",            "isosceles-triangle", 10952, 2850, 850, 499,
     dict(rotation_angle=270, **FILL(ORANGE, ORANGE, 20))),
]

# Remove only a previous drawing of this scene, leaving other shapes intact.
if wa.shape.count(match=GROUP_NAME)["count"]:
    wa.shape.delete_many(match=GROUP_NAME)

indices = []
grouped = False
try:
    for _label, shape_type, x, y, w, h, style in SHAPES:
        created = wa.shape.upsert(
            "create",
            origin="page",
            shape_type=shape_type,
            x=x,
            y=y,
            width=w,
            height=h,
            **style,
        )
        indices.append(int(created["index"]))
    wa.shape.group(indices=indices, name=GROUP_NAME)
    grouped = True
finally:
    # Remove any ungrouped pieces left behind on an error or a script timeout so reruns do not
    # stack orphans. After Stop the host refuses every further tool call, this delete included,
    # so the pieces can stay on the page.
    if indices and not grouped:
        try:
            wa.shape.delete_many(indices=indices)
        except Exception as cleanup_exc:
            print(f"Cleanup failed: {cleanup_exc}")

print(f"{GROUP_NAME} drawn with {len(indices)} shapes")
