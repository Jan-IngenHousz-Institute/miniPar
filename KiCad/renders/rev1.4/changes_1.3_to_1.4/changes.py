"""What changed on the miniPAR board from rev 1.3 to rev 1.4: 3D renders of both sides, an overview,
and two side-by-side copper views.

Run with the Python that has pcbnew (/usr/bin/python3 on Linux), from anywhere:
    /usr/bin/python3 KiCad/renders/rev1.4/changes_1.3_to_1.4/changes.py
rev 1.3 is read from git (commit REV13 below); rev 1.4 is the working-copy board.
The 3D pair comes from compare-3d.py, which finds the changed parts itself; DESCRIBE only says
what they are for. Every coordinate in the copper views was printed from pcbnew first (pads,
footprints), then placed. Those plots are seen from the top, also for B.Cu.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile

SALVAGE = "/home/lukasz/Repos/pcb-scripts-salvage"
sys.path.insert(0, SALVAGE + "/skill-draft/kicad-layout/scripts")
import boardview
from boardview import Board, side_by_side, NET_COLORS, RED, BLUE, GREEN, MAGENTA, GREY, BLACK

REV13 = "34d29ad"   # "PCB - add bno086 over SPI": the last rev 1.3 board
HERE = os.path.dirname(os.path.abspath(__file__))
KICAD = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
PCB14 = os.path.join(KICAD, "miniParMain.kicad_pcb")

tmp = tempfile.mkdtemp(prefix="minipar_rev13_")
atexit.register(shutil.rmtree, tmp, ignore_errors=True)
PCB13 = os.path.join(tmp, "miniParMain.kicad_pcb")
with open(PCB13, "w") as fh:
    fh.write(subprocess.run(["git", "-C", KICAD, "show", REV13 + ":KiCad/miniParMain.kicad_pcb"],
                            check=True, capture_output=True, text=True).stdout)

b13 = Board(PCB13, tmp)        # separate outdirs: the SVG cache is named by layer only
b14 = Board(PCB14, HERE)

WIRE, NEW, GONE, PART, LAYOUT = "wiring", "new part", "removed", "part change", "layout"
boardview.CLASS_COLOR.update({WIRE: RED, NEW: GREEN, GONE: GREY, PART: BLUE, LAYOUT: MAGENTA})

RX = "Net-(U8-U0RXD{slash}GPIO20)"
TX = "Net-(U8-U0TXD{slash}GPIO21)"
C = [tuple(c) for c in NET_COLORS]

# ------------------------------------------------------------------ 0, 1  both sides in 3D
DESCRIBE = [
    "R1,R9=510 R, on the UART to J1",
    "R10,R11=5.1K pull-ups on the boot straps",
    "R15=pull-up of the old BNO reset net",
    "JP3=jumper of the old BNO reset net",
    "R4,TP1=old GPIO20 test point",
    "TP2=GND test point",
    "J1=8-pin 0.5 mm FFC flasher",
    "C3,Y2,R7,R8,R29,R30=room for the U8 rework",
    "U1=AS7341-DLGT \u2192 AS7343L-DLGM, pin compatible",
    "J2=16-pin USB-C, same land pattern",
    "D1=1N4148WT \u2192 1N4148W, to match its SOD-123 pads",
]
for side, name in (("front", "0_front_3d.png"), ("back", "1_back_3d.png")):
    subprocess.run([sys.executable, SALVAGE + "/curated/tools/compare-3d.py", PCB14, REV13, "--side", side,
                    "-o", os.path.join(HERE, name)] + [a for d in DESCRIBE for a in ("--describe", d)],
                   check=True)

# ------------------------------------------------------------------ overview (rev 1.4 board)
b14.overview([
    (1, [b14.pad("U6", "14"), b14.pad("U8", "4")], "BNO INT (U6.14) moved from GPIO21 to GPIO0 (U8.4)", WIRE),
    (2, [b14.pad("U6", "11")], "BNO NRST (U6.11) now on BOOT: GPIO9, R12, JP1, J1.1", WIRE),
    (3, [(90.78, 91.7), (90.88, 89.6)], "R15 pull-up and JP3 jumper of the old reset_BNO removed", GONE),
    (4, ["R10", "R11"], "R10, R11 5.1K pull-ups on GPIO2 (PS0/WAKE) and GPIO8 (CS)", NEW),
    (5, ["J1"], "J1 8-pin 0.5 mm FFC flasher, bottom: BOOT, RX, TX, EN, GND, V+", NEW),
    (6, ["R1", "R9"], "R1, R9 510 R in series on GPIO21 TX and GPIO20 RX to J1", NEW),
    (7, [(92.47, 82.3), (89.3, 82.2), (89.4, 84.2)], "R4, TP1, TP2 removed (old GPIO20 test point)", GONE),
    (8, [b14.pad("J5", "3")], "J5 pin 3 off GPIO0 (SCL_2 gone); joins SCL only through R3 (DNP)", WIRE),
    (9, ["U1"], "U1 AS7341-DLGT to AS7343L-DLGM, pin compatible", PART),
    (10, ["J2"], "J2: 16-pin USB-C, Amphenol 12402012E212A, same land pattern", PART),
    (11, ["D1"], "D1 value 1N4148WT to 1N4148W, to match its SOD-123 pads", PART),
    (12, ["C3", "Y2", "C11", "R2", "R7", "R8", "R29", "R30", "R31", "D3"],
     "Moved: C3, Y2, C11, R2, R7, R8, R29, R30 (U8 rework room), R31, D3; JP2 on the bottom", LAYOUT),
    (13, [], "Not marked: 16 0603 parts from hand-solder to standard pads (C1-C13, R3, R5-R8)", PART),
    (14, [], "Not marked: tracks 516 to 620, vias 103 to 114; silkscreen refs 0.8 mm, V1.4", LAYOUT),
    (15, [], "Not marked: footprints, 3D models in project library; part numbers on fitted parts", PART),
], "2_overview.png", "miniPAR rev 1.3 to rev 1.4: what changed",
   "rev 1.4 board, F.Cu shown; J1 and JP2 sit on B.Cu. Markers 3 and 7 are where removed parts were",
   layers="F.Cu,Edge.Cuts")

# ------------------------------------------------------------------ 3  BNO086 pins and boot pull-ups
AT, SZ, PX = (96.0, 96.5), (17.0, 24.0), 700
LEG1 = [(C[0], "BNO INT, U6.14: rev 1.3 to GPIO21 (U8.24), rev 1.4 to GPIO0 (U8.4)"),
        (C[1], "BNO NRST, U6.11: rev 1.3 own net with R15 and JP3; rev 1.4 on BOOT (GPIO9)"),
        (C[2], "WAKE / PS0: GPIO2 (U8.6) to U6.6; rev 1.4 adds R10 pull-up"),
        (C[3], "CS: GPIO8 (U8.14) to U6.18; rev 1.4 adds R11 pull-up"),
        (C[4], "SCL_2, rev 1.3 only: GPIO0 to J5.3 and R3")]

a = b13.view("F.Cu,B.Cu,Edge.Cuts", at=AT, size=SZ, width_px=PX, bw=True)
a.nets({"INT_BNO": (C[0], ""), "reset_BNO": (C[1], ""), "WAKE_BNO": (C[2], ""), "CS": (C[3], ""),
        "SCL_2": (C[4], "")})
a.pin("U8", "24", "GPIO21", at=(101.6, 87.2), color=C[0])
a.pin("U8", "4", "GPIO0 = SCL_2", at=(100.6, 96.6), color=C[4])
a.pin("U6", "11", "NRST", at=(97.6, 101.2), color=C[1])
a.pin("R15", "1", "R15", at=(89.4, 94.2), color=C[1])
a.pin("JP3", "1", "JP3 (bottom)", at=(91.2, 86.4), color=C[1])
a.caption("rev 1.3")
a.scalebar(2)

b = b14.view("F.Cu,B.Cu,Edge.Cuts", at=AT, size=SZ, width_px=PX, bw=True)
b.nets({"INT_BNO": (C[0], ""), "BOOT": (C[1], ""), "WAKE_BNO": (C[2], ""), "CS": (C[3], "")})
b.pin("U8", "4", "GPIO0", at=(100.6, 96.6), color=C[0])
b.pin("U8", "15", "GPIO9 (BOOT)", at=(101.0, 87.2), color=C[1])
b.pin("U6", "11", "NRST", at=(97.6, 101.2), color=C[1])
b.pin("R10", "1", "R10 5.1K", at=(99.6, 107.2), color=C[2])
b.pin("R11", "1", "R11 5.1K", at=(90.6, 86.4), color=C[3])
b.caption("rev 1.4")
b.scalebar(2)

side_by_side([[a, b]], os.path.join(HERE, "3_bno_pins.png"),
             "3  BNO086: INT to GPIO0, NRST onto BOOT, pull-ups on the boot straps",
             "F.Cu + B.Cu, top view; B.Cu paler. GPIO2, GPIO8 and GPIO9 are ESP32-C3 boot straps, now all pulled up",
             legend=LEG1)

# ------------------------------------------------------------------ 4  flasher connector and UART
AT2, SZ2 = (96.5, 82.0), (17.0, 16.0)
LEG2 = [(C[0], "GPIO20 / U0RXD: rev 1.3 to R4 and test point TP1; rev 1.4 through R9 to J1.2 (Rxd)"),
        (C[1], "GPIO21 / U0TXD: rev 1.3 BNO INT; rev 1.4 through R1 to J1.3 (Txd)"),
        (C[2], "BOOT (GPIO9): rev 1.4 also to J1.1"),
        (C[3], "reset_EN (CHIP_EN): rev 1.4 also to J1.4")]

a = b13.view("F.Cu,B.Cu,Edge.Cuts", at=AT2, size=SZ2, width_px=PX, bw=True)
a.nets({RX: (C[0], ""), "Net-(R4-Pad2)": (C[0], ""), "INT_BNO": (C[1], ""), "BOOT": (C[2], ""),
        "reset_EN": (C[3], "")})
a.pin("R4", "2", "R4 (bottom)", at=(94.0, 78.6), color=C[0])
a.pin("TP1", "1", "TP1", at=(89.6, 79.0), color=C[0])
a.circle((89.4, 84.2), 0.55, color=BLACK, width=4)
a.label((90.4, 84.9), "TP2 GND (bottom)", size=22, color=BLACK, bold=True)
a.pin("U8", "24", "GPIO21 = BNO INT", at=(100.0, 85.6), color=C[1])
a.pin("U8", "23", "GPIO20", at=(102.6, 87.6), color=C[0])
a.caption("rev 1.3")
a.scalebar(2)

b = b14.view("F.Cu,B.Cu,Edge.Cuts", at=AT2, size=SZ2, width_px=PX, bw=True)
b.nets({RX: (C[0], ""), "Rxd": (C[0], ""), TX: (C[1], ""), "Txd": (C[1], ""), "BOOT": (C[2], ""),
        "reset_EN": (C[3], "")})
b.pin("R1", "1", "R1 510R", at=(90.0, 87.9), color=C[1])
b.pin("U8", "24", "GPIO21", at=(100.4, 85.6), color=C[1])
b.pin("U8", "23", "GPIO20", at=(102.6, 87.6), color=C[0])
b.pin("R9", "1", "R9 510R", at=(94.0, 87.9), color=C[0])
b.pin("J1", "1", "J1 FFC (bottom)", at=(101.6, 79.4), color=C[2])
b.caption("rev 1.4")
b.scalebar(2)

side_by_side([[a, b]], os.path.join(HERE, "4_flasher_uart.png"),
             "4  UART0 to the new J1 flasher connector",
             "F.Cu + B.Cu, top view; B.Cu paler. R4, TP1 and TP2 are gone; J1 is an 8-pin 0.5 mm FFC on the bottom",
             legend=LEG2)
print("done")
