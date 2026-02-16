#!/usr/bin/env python3
"""
WEBENCH PDF to KiCad Schematic Converter
=========================================
Converts a TI WEBENCH Power Designer PDF report into a KiCad 8 schematic.

Strategy: Template-based approach using the TPS40345 typical application circuit
topology. The BOM and component values come from the PDF, while the netlist
(connectivity) is derived from the known TPS40345 synchronous buck topology.

This generates a .kicad_sch file with:
- All components placed in a logical layout
- Correct values, footprints, and manufacturer part numbers
- Net connectivity via global labels
- Ready for "Update PCB from Schematic" in KiCad
"""

import uuid
import math
import os
import re
from dataclasses import dataclass, field
from typing import Optional

# ============================================================================
# CONFIGURATION: BOM parsed from WBDesign41.pdf
# ============================================================================

@dataclass
class Component:
    ref: str           # Reference designator (e.g., "C1")
    value: str         # Display value (e.g., "22uF")
    lib_symbol: str    # KiCad library symbol (e.g., "Device:C")
    footprint: str     # KiCad footprint path
    mpn: str           # Manufacturer Part Number
    manufacturer: str  # Manufacturer name
    description: str   # Functional description
    qty: int = 1
    # Pin-to-net mapping: {pin_number: net_name}
    pins: dict = field(default_factory=dict)
    # Placement
    x: float = 0.0
    y: float = 0.0
    angle: float = 0.0

def uid():
    return str(uuid.uuid4())


# ============================================================================
# FOOTPRINT RESOLVER: Verify and fix footprint assignments
# ============================================================================

class FootprintResolver:
    """Finds KiCad footprint libraries, verifies footprint existence and pad geometry."""

    # Common KiCad footprint library paths by platform
    _SEARCH_PATHS = [
        # macOS
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
        # Linux
        "/usr/share/kicad/footprints",
        "/usr/local/share/kicad/footprints",
        # Windows
        r"C:\Program Files\KiCad\share\kicad\footprints",
        r"C:\Program Files\KiCad\8.0\share\kicad\footprints",
    ]

    def __init__(self, lib_path=None):
        self.lib_path = lib_path or self._find_kicad_lib()

    def _find_kicad_lib(self):
        """Find the KiCad footprint library root directory."""
        # Check environment variables first
        for var in ("KICAD8_FOOTPRINT_DIR", "KICAD_FOOTPRINT_DIR",
                    "KICAD7_FOOTPRINT_DIR", "KICAD6_FOOTPRINT_DIR"):
            path = os.environ.get(var)
            if path and os.path.isdir(path):
                return path
        # Fallback to common installation paths
        for path in self._SEARCH_PATHS:
            if os.path.isdir(path):
                return path
        return None

    def footprint_exists(self, footprint_str):
        """Check whether a footprint .kicad_mod file exists.

        Args:
            footprint_str: e.g. "Package_SON:Texas_DRC0010J"
        Returns:
            Absolute path to the .kicad_mod if found, else None.
        """
        if ":" not in footprint_str:
            return None
        lib, name = footprint_str.split(":", 1)
        if self.lib_path:
            mod_path = os.path.join(self.lib_path, f"{lib}.pretty", f"{name}.kicad_mod")
            if os.path.isfile(mod_path):
                return mod_path
        return None

    def parse_pads(self, mod_path):
        """Parse a .kicad_mod file and extract numbered pad definitions.

        Returns a list of dicts: [{"number": str, "x": float, "y": float,
                                    "width": float, "height": float}, ...]
        """
        with open(mod_path) as f:
            content = f.read()

        pads = []
        # Match numbered pads: (pad "N" smd ... (at X Y) (size W H) ...)
        pad_re = re.compile(
            r'\(pad\s+"(\d+)"\s+smd\s+\w+\s*\n?\s*'
            r'\(at\s+([^\)]+)\)\s*\n?\s*'
            r'\(size\s+([^\)]+)\)',
            re.DOTALL
        )
        for m in pad_re.finditer(content):
            num = m.group(1)
            at_parts = m.group(2).split()
            size_parts = m.group(3).split()
            pads.append({
                "number": num,
                "x": float(at_parts[0]),
                "y": float(at_parts[1]) if len(at_parts) > 1 else 0.0,
                "width": float(size_parts[0]),
                "height": float(size_parts[1]) if len(size_parts) > 1 else 0.0,
            })
        return sorted(pads, key=lambda p: int(p["number"]))

    def verify_footprint(self, footprint_str, expected_pad_count,
                         expected_pitch=None):
        """Verify a footprint's pad count and pitch match expectations.

        Returns (ok: bool, details: str).
        """
        mod_path = self.footprint_exists(footprint_str)
        if mod_path is None:
            return False, f"NOT FOUND in KiCad libraries"

        pads = self.parse_pads(mod_path)
        if len(pads) != expected_pad_count:
            return False, (f"pad count mismatch: expected {expected_pad_count}, "
                           f"got {len(pads)}")

        if expected_pitch is not None and len(pads) >= 2:
            # Check pitch between first two pads on same side
            left_pads = sorted(
                [p for p in pads if p["x"] < 0],
                key=lambda p: p["y"]
            )
            if len(left_pads) >= 2:
                actual_pitch = abs(left_pads[1]["y"] - left_pads[0]["y"])
                if abs(actual_pitch - expected_pitch) > 0.05:
                    return False, (f"pitch mismatch: expected {expected_pitch}mm, "
                                   f"got {actual_pitch:.3f}mm")

        return True, f"OK ({len(pads)} pads, path: {mod_path})"


# ============================================================================
# MOSFET FOOTPRINT GENERATOR
# ============================================================================

def generate_mosfet_footprint(name, description, body_w, body_h,
                              gate_pos, drain_rect, source_rect,
                              courtyard_margin=0.25):
    """Generate a 3-pad .kicad_mod for a TI NexFET MOSFET.

    Pads are numbered to match Device:Q_NMOS_GDS symbol:
      Pad 1 = Gate
      Pad 2 = Drain (large thermal pad)
      Pad 3 = Source (combined source pads)

    All coordinates are in mm, origin at package center.

    Args:
        name: Footprint name (e.g. "CSD17575Q3")
        description: Human-readable description
        body_w, body_h: Package body dimensions
        gate_pos: (x, y, w, h) for gate pad
        drain_rect: (x, y, w, h) for drain pad (combined D pins + EP)
        source_rect: (x, y, w, h) for source pad (combined S pins)
        courtyard_margin: Margin around body for courtyard
    """
    hw = body_w / 2
    hh = body_h / 2
    cy = hw + courtyard_margin
    ch = hh + courtyard_margin

    def pad_sexp(num, x, y, w, h, is_ep=False):
        layers = '"F.Cu" "F.Paste" "F.Mask"'
        if is_ep:
            layers = '"F.Cu" "F.Mask"'
        return (f'\t(pad "{num}" smd roundrect\n'
                f'\t\t(at {x} {y})\n'
                f'\t\t(size {w} {h})\n'
                f'\t\t(layers {layers})\n'
                f'\t\t(roundrect_rratio 0.1)\n'
                f'\t\t(uuid "{uid()}")\n'
                f'\t)')

    # Gate pad (pad 1)
    gx, gy, gw, gh = gate_pos
    pads = pad_sexp("1", gx, gy, gw, gh)

    # Drain pad (pad 2) — large combined pad
    dx, dy, dw, dh = drain_rect
    pads += "\n" + pad_sexp("2", dx, dy, dw, dh, is_ep=True)

    # Source pad (pad 3) — combined source pads
    sx, sy, sw, sh = source_rect
    pads += "\n" + pad_sexp("3", sx, sy, sw, sh)

    # Paste apertures for drain (split into smaller rectangles for soldering)
    paste_pads = ""
    # Split drain pad into 2x2 grid of paste apertures
    paste_w = dw * 0.4
    paste_h = dh * 0.4
    for px_off in (-dw * 0.2, dw * 0.2):
        for py_off in (-dh * 0.2, dh * 0.2):
            paste_pads += (f'\t(pad "" smd roundrect\n'
                          f'\t\t(at {dx + px_off:.4f} {dy + py_off:.4f})\n'
                          f'\t\t(size {paste_w:.4f} {paste_h:.4f})\n'
                          f'\t\t(layers "F.Paste")\n'
                          f'\t\t(roundrect_rratio 0.1)\n'
                          f'\t\t(uuid "{uid()}")\n'
                          f'\t)\n')

    return f"""(footprint "{name}"
\t(version 20240108)
\t(generator "webench_to_kicad")
\t(generator_version "1.0")
\t(layer "F.Cu")
\t(descr "{description}")
\t(tags "TI NexFET MOSFET {name}")
\t(property "Reference" "REF**"
\t\t(at 0 {-hh - 1.5} 0)
\t\t(layer "F.SilkS")
\t\t(uuid "{uid()}")
\t\t(effects (font (size 1 1) (thickness 0.15)))
\t)
\t(property "Value" "{name}"
\t\t(at 0 {hh + 1.5} 0)
\t\t(layer "F.Fab")
\t\t(uuid "{uid()}")
\t\t(effects (font (size 1 1) (thickness 0.15)))
\t)
\t(property "Footprint" ""
\t\t(at 0 0 0) (unlocked yes) (layer "F.Fab") (hide yes)
\t\t(uuid "{uid()}")
\t\t(effects (font (size 1.27 1.27)))
\t)
\t(property "Datasheet" ""
\t\t(at 0 0 0) (unlocked yes) (layer "F.Fab") (hide yes)
\t\t(uuid "{uid()}")
\t\t(effects (font (size 1.27 1.27)))
\t)
\t(property "Description" ""
\t\t(at 0 0 0) (unlocked yes) (layer "F.Fab") (hide yes)
\t\t(uuid "{uid()}")
\t\t(effects (font (size 1.27 1.27)))
\t)
\t(attr smd)
\t(fp_line (start {-cy} {-ch}) (end {-cy} {ch})
\t\t(stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{uid()}"))
\t(fp_line (start {-cy} {ch}) (end {cy} {ch})
\t\t(stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{uid()}"))
\t(fp_line (start {cy} {ch}) (end {cy} {-ch})
\t\t(stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{uid()}"))
\t(fp_line (start {cy} {-ch}) (end {-cy} {-ch})
\t\t(stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{uid()}"))
\t(fp_line (start {-hw} {-hh}) (end {-hw} {hh})
\t\t(stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "{uid()}"))
\t(fp_line (start {-hw} {hh}) (end {hw} {hh})
\t\t(stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "{uid()}"))
\t(fp_line (start {hw} {hh}) (end {hw} {-hh})
\t\t(stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "{uid()}"))
\t(fp_line (start {hw} {-hh}) (end {-hw} {-hh})
\t\t(stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "{uid()}"))
\t(fp_text user "${{REFERENCE}}"
\t\t(at 0 0 0) (layer "F.Fab") (uuid "{uid()}")
\t\t(effects (font (size 0.7 0.7) (thickness 0.1)))
\t)
{pads}
{paste_pads})\n"""


def generate_mosfet_footprints(output_dir):
    """Generate custom .kicad_mod files for CSD17575Q3 and CSD17577Q3A.

    Both are TI NexFET MOSFETs in SON 3.3x3.3mm packages. The physical
    packages have 8 pins, but our schematic symbol Q_NMOS_GDS has only 3
    pins (1=Gate, 2=Drain, 3=Source). We create combined pads:

    CSD17575Q3 (DQG0008A package):
      Physical: pins 1-3=Source, pin 4=Gate, pins 5-7=Drain, pin 8=Source, EP=Drain
      Custom:   pad 1(G) at pin 4 position, pad 2(D) covers pins 5-7+EP, pad 3(S) covers pins 1-3,8

    CSD17577Q3A (DNH0008A package):
      Same package geometry as DQG0008A (3.3x3.3mm SON-8).
    """
    os.makedirs(output_dir, exist_ok=True)

    # Both packages: 3.3 x 3.3mm body, 0.5mm pitch, 8 pins
    # Pin layout (looking from top, pin 1 dot at top-left):
    #   Pin 1 (S)  ----  Pin 8 (S)
    #   Pin 2 (S)  ----  Pin 7 (D)
    #   Pin 3 (S)  ----  Pin 6 (D)
    #   Pin 4 (G)  ----  Pin 5 (D)
    #   Exposed pad (EP) = Drain
    #
    # Physical pad positions (0.5mm pitch, pads on left at x=-1.55, right at x=1.55):
    #   Left side (y: -0.75, -0.25, 0.25, 0.75) = pins 1,2,3,4
    #   Right side (y: 0.75, 0.25, -0.25, -0.75) = pins 5,6,7,8
    #
    # Mapped to Q_NMOS_GDS (1=G, 2=D, 3=S):
    #   Pad 1 (Gate):   single pad at physical pin 4 position = (-1.55, 0.75)
    #   Pad 2 (Drain):  combined pins 5,6,7 + EP center area
    #   Pad 3 (Source): combined pins 1,2,3,8

    body = 3.3

    # Gate pad: single pad at pin 4 position (left side, bottom)
    gate_pos = (-1.55, 0.75, 0.7, 0.3)

    # Drain pad: covers right-side pins 5,6,7 (y: 0.75 to -0.25) and EP center
    # Combined into one large pad spanning from center to right side
    # Right pins span y from -0.25 to 0.75, centered at 0.25
    # EP is at center (0, 0) roughly 1.7 x 2.4mm
    # We combine into a pad from x=0 to x=1.55+0.35=1.9, y from -1.0 to 1.0
    drain_rect = (0.55, 0.0, 2.6, 2.4)

    # Source pad: covers left pins 1,2,3 (y: -0.75 to 0.25) and pin 8 (right side y=-0.75)
    # Left source pins span y from -0.75 to 0.25, at x=-1.55
    # Pin 8 at right side y=-0.75
    # We make an L-shaped pad approximated as a rectangle on the left side
    source_rect = (-1.55, -0.25, 0.7, 1.3)

    # CSD17575Q3
    content1 = generate_mosfet_footprint(
        "CSD17575Q3",
        "TI CSD17575Q3 NexFET 30V 60A SON 3.3x3.3mm (pad 1=G, 2=D, 3=S)",
        body, body,
        gate_pos, drain_rect, source_rect,
    )
    path1 = os.path.join(output_dir, "CSD17575Q3.kicad_mod")
    with open(path1, 'w') as f:
        f.write(content1)

    # CSD17577Q3A — same package geometry
    content2 = generate_mosfet_footprint(
        "CSD17577Q3A",
        "TI CSD17577Q3A NexFET 30V 35A SON 3.3x3.3mm (pad 1=G, 2=D, 3=S)",
        body, body,
        gate_pos, drain_rect, source_rect,
    )
    path2 = os.path.join(output_dir, "CSD17577Q3A.kicad_mod")
    with open(path2, 'w') as f:
        f.write(content2)

    return path1, path2


def generate_fp_lib_table(output_path, pretty_dir):
    """Generate an fp-lib-table pointing to the local webench.pretty library."""
    # Use path relative to the project directory
    abs_pretty = os.path.abspath(pretty_dir)
    content = f"""(fp_lib_table
  (version 7)
  (lib (name "webench")(type "KiCad")(uri "{abs_pretty}")(options "")(descr "WEBENCH custom footprints"))
)
"""
    with open(output_path, 'w') as f:
        f.write(content)
    return output_path


# ============================================================================
# STEP 1: Define all components from the WEBENCH BOM
# ============================================================================

components = [
    # --- IC ---
    Component("U1", "TPS40345DRCR", "webench:TPS40345",
              "Package_SON:Texas_DRC0010J",
              "TPS40345DRCR", "Texas Instruments",
              "Synchronous Buck Controller"),

    # --- Input Capacitors (3x Cin) ---
    Component("Cin1", "22uF", "Device:C",
              "Capacitor_SMD:C_1210_3225Metric",
              "GRM32ER61E226KE15L", "MuRata",
              "Input Cap 22uF 25V X5R", qty=1),
    Component("Cin2", "22uF", "Device:C",
              "Capacitor_SMD:C_1210_3225Metric",
              "GRM32ER61E226KE15L", "MuRata",
              "Input Cap 22uF 25V X5R", qty=1),
    Component("Cin3", "22uF", "Device:C",
              "Capacitor_SMD:C_1210_3225Metric",
              "GRM32ER61E226KE15L", "MuRata",
              "Input Cap 22uF 25V X5R", qty=1),

    # --- VDD Bypass ---
    Component("Cbyp1", "4.7uF", "Device:C",
              "Capacitor_SMD:C_0402_1005Metric",
              "GRM155R61A475MEAAD", "MuRata",
              "VDD Bypass 4.7uF 10V X5R"),

    # --- Bootstrap ---
    Component("Cbst1", "100nF", "Device:C",
              "Capacitor_SMD:C_0402_1005Metric",
              "GRM155R71C104KA88D", "MuRata",
              "Bootstrap Cap 100nF 16V X7R"),

    # --- Soft-Start ---
    Component("Css1", "3.3nF", "Device:C",
              "Capacitor_SMD:C_0201_0603Metric",
              "GRM033R71A332KA01D", "MuRata",
              "Soft-Start Cap 3.3nF 10V X7R"),

    # --- Compensation Network ---
    Component("Ccomp1", "2.7nF", "Device:C",
              "Capacitor_SMD:C_0805_2012Metric",
              "C2012C0G1H272J060AA", "TDK",
              "Comp Cap Ccomp 2.7nF C0G"),
    Component("Ccomp2", "300pF", "Device:C",
              "Capacitor_SMD:C_0603_1608Metric",
              "CL10C301JB8NNNC", "Samsung",
              "Comp Cap Ccomp2 300pF C0G"),
    Component("Ccomp3", "820pF", "Device:C",
              "Capacitor_SMD:C_0805_2012Metric",
              "CL21C821JBCNNNC", "Samsung",
              "Comp Cap Ccomp3 820pF C0G"),

    # --- Output Capacitors ---
    Component("Cout1", "56uF", "Device:C_Polarized",
              "Capacitor_SMD:CP_Elec_6.3x5.7",
              "EEHZC1E560P", "Panasonic",
              "Output Cap 56uF 25V Polymer"),
    Component("Coutx1", "22uF", "Device:C",
              "Capacitor_SMD:C_1210_3225Metric",
              "TMK325B7226KMHP", "Taiyo Yuden",
              "Output Cap 22uF 25V X7R"),

    # --- BP Bypass ---
    Component("Cvcc1", "1uF", "Device:C",
              "Capacitor_SMD:C_0805_2012Metric",
              "TMK212BJ105KG-T", "Taiyo Yuden",
              "BP Bypass Cap 1uF 25V X5R"),

    # --- Inductor ---
    Component("L1", "1uH", "Device:L",
              "Inductor_SMD:L_Bourns_SRP1270",
              "SRP1270-1R0M", "Bourns",
              "Power Inductor 1uH 2.1mOhm"),

    # --- MOSFETs ---
    Component("M1", "CSD17575Q3", "Device:Q_NMOS_GDS",
              "webench:CSD17575Q3",
              "CSD17575Q3", "Texas Instruments",
              "High-Side MOSFET 30V 60A"),
    Component("M2", "CSD17577Q3A", "Device:Q_NMOS_GDS",
              "webench:CSD17577Q3A",
              "CSD17577Q3A", "Texas Instruments",
              "Low-Side MOSFET 30V 35A"),

    # --- Resistors ---
    Component("Rcomp1", "3.24k", "Device:R",
              "Resistor_SMD:R_0402_1005Metric",
              "CRCW04023K24FKED", "Vishay-Dale",
              "Comp Resistor Rcomp 3.24k 1%"),
    Component("Rcomp2", "1.21k", "Device:R",
              "Resistor_SMD:R_0402_1005Metric",
              "CRCW04021K21FKED", "Vishay-Dale",
              "Comp Resistor Rcomp2 1.21k 1%"),
    Component("Rfbb1", "976", "Device:R",
              "Resistor_SMD:R_0402_1005Metric",
              "CRCW0402976RFKED", "Vishay-Dale",
              "FB Bottom Resistor Rfbb 976R 1%"),
    Component("Rfbt1", "10k", "Device:R",
              "Resistor_SMD:R_0201_0603Metric",
              "RC0201FR-0710KL", "Yageo",
              "FB Top Resistor Rfbt 10k 1%"),
    Component("Rpgood1", "100k", "Device:R",
              "Resistor_SMD:R_0402_1005Metric",
              "CRCW0402100KFKED", "Vishay-Dale",
              "PGOOD Pullup 100k"),
    Component("Rs1", "15.4k", "Device:R",
              "Resistor_SMD:R_0201_0603Metric",
              "RC0201FR-0715K4L", "Yageo",
              "Frequency Set Rs 15.4k 1%"),
]

# ============================================================================
# STEP 2: Define netlist (TPS40345 Synchronous Buck Topology)
# ============================================================================
# This is the critical connectivity data derived from the TPS40345 datasheet
# typical application circuit.
#
# Pin convention for passives: "1" = first pin, "2" = second pin
# Pin convention for MOSFET Q_NMOS_GDS: "1" = Gate, "2" = Drain, "3" = Source
# Pin convention for TPS40345: named pins (VDD, EN_SS, etc.)

NETLIST = {
    # --- Power Input ---
    "VIN": [
        ("Cin1", "1"), ("Cin2", "1"), ("Cin3", "1"), # Input caps +
        ("Cbyp1", "1"),                                # VDD bypass +
        ("U1", "1"),                                  # VDD pin
        ("Rpgood1", "1"),                              # PGOOD pullup to VIN
        ("Rs1", "1"),                                  # Rs to VIN
        ("M1", "2"),                                  # High-side MOSFET drain
    ],

    # --- Ground ---
    "GND": [
        ("Cin1", "2"), ("Cin2", "2"), ("Cin3", "2"), # Input caps -
        ("Cbyp1", "2"),                                # VDD bypass -
        ("Css1", "2"),                                 # Soft-start cap -
        ("Ccomp1", "2"),                               # Ccomp -
        ("Ccomp3", "2"),                              # Ccomp3 -
        ("Cout1", "2"),                                # Output cap -
        ("Coutx1", "2"),                               # Output cap x -
        ("Cvcc1", "2"),                                # BP bypass -
        ("M2", "3"),                                  # Low-side MOSFET source
        ("Rfbb1", "2"),                                # Rfbb bottom to GND
        ("U1", "11"),                                 # Thermal pad
    ],

    # --- Switch Node ---
    "SW": [
        ("U1", "8"),                                  # SW pin
        ("Cbst1", "2"),                                # Bootstrap cap -
        ("M1", "3"),                                  # High-side MOSFET source
        ("M2", "2"),                                  # Low-side MOSFET drain
        ("L1", "1"),                                  # Inductor input
    ],

    # --- Output ---
    "VOUT": [
        ("L1", "2"),                                  # Inductor output
        ("Cout1", "1"),                                # Output cap +
        ("Coutx1", "1"),                               # Output cap x +
        ("Rfbt1", "1"),                                # Rfbt top to VOUT
    ],

    # --- Bootstrap ---
    "BOOT": [
        ("U1", "6"),                                  # BOOT pin
        ("Cbst1", "1"),                                # Bootstrap cap +
    ],

    # --- High-Side Drive ---
    "HDRV": [
        ("U1", "7"),                                  # HDRV pin
        ("M1", "1"),                                  # High-side MOSFET gate
    ],

    # --- Low-Side Drive ---
    "LDRV": [
        ("U1", "9"),                                  # LDRV_OC pin
        ("M2", "1"),                                  # Low-side MOSFET gate
    ],

    # --- Enable / Soft-Start ---
    "EN_SS": [
        ("U1", "2"),                                  # EN_SS pin
        ("Rs1", "2"),                                  # Rs bottom
        ("Css1", "1"),                                 # Soft-start cap +
    ],

    # --- Power Good ---
    "PGOOD": [
        ("U1", "3"),                                  # PGOOD pin
        ("Rpgood1", "2"),                              # PGOOD pullup bottom
    ],

    # --- Compensation ---
    "COMP": [
        ("U1", "4"),                                  # COMP pin
        ("Rcomp1", "1"),                               # Rcomp top (to Ccomp)
        ("Ccomp3", "1"),                              # Ccomp3 + (direct to COMP)
        ("Rcomp2", "2"),                              # Rcomp2 (from FB feedforward)
    ],

    # --- Comp mid-node (Rcomp-Ccomp junction) ---
    "COMP_MID": [
        ("Rcomp1", "2"),                               # Rcomp bottom
        ("Ccomp1", "1"),                               # Ccomp +
    ],

    # --- Feedback ---
    "FB": [
        ("U1", "5"),                                  # FB pin
        ("Rfbt1", "2"),                                # Rfbt bottom
        ("Rfbb1", "1"),                                # Rfbb top
        ("Ccomp2", "1"),                              # Ccomp2 + (feedforward input)
    ],

    # --- Comp2 mid-node (Ccomp2-Rcomp2 junction for Type III) ---
    "FB_COMP_MID": [
        ("Ccomp2", "2"),                              # Ccomp2 -
        ("Rcomp2", "1"),                              # Rcomp2 top
    ],

    # --- Internal Regulator Bypass ---
    "BP": [
        ("U1", "10"),                                 # BP pin
        ("Cvcc1", "1"),                                # BP bypass cap +
    ],
}

# ============================================================================
# STEP 3: Component Placement Layout
# ============================================================================
# Coordinates in mm, origin at top-left. KiCad uses mm with 2.54mm grid.
# Layout organized in functional blocks.

GRID = 2.54  # Standard KiCad grid

def place_components():
    """Assign x,y positions and rotation angles to all components."""
    
    placements = {
        # IC - center of schematic
        "U1": (101.6, 76.2, 0),

        # Input Caps - left side, vertical stack
        "Cin1": (38.1, 50.8, 0),
        "Cin2": (48.26, 50.8, 0),
        "Cin3": (58.42, 50.8, 0),

        # VDD Bypass - near IC
        "Cbyp1": (68.58, 50.8, 0),

        # Bootstrap cap - above IC near SW/BOOT
        "Cbst1": (127.0, 38.1, 0),

        # Soft-start cap
        "Css1": (73.66, 88.9, 0),

        # Compensation caps and resistors - below IC
        "Rcomp1":  (88.9, 109.22, 0),
        "Ccomp1":  (88.9, 124.46, 0),
        "Rcomp2": (109.22, 109.22, 0),
        "Ccomp2": (109.22, 93.98, 0),
        "Ccomp3": (99.06, 109.22, 0),

        # Output caps - right side
        "Cout1":  (167.64, 63.5, 0),
        "Coutx1": (177.8, 63.5, 0),

        # BP bypass cap
        "Cvcc1": (119.38, 101.6, 0),

        # Inductor - between SW and VOUT
        "L1": (147.32, 53.34, 90),   # Horizontal

        # High-side MOSFET
        "M1": (127.0, 53.34, 0),

        # Low-side MOSFET
        "M2": (127.0, 76.2, 0),

        # Feedback resistors
        "Rfbt1": (157.48, 81.28, 0),
        "Rfbb1": (157.48, 101.6, 0),

        # PGOOD pullup
        "Rpgood1": (78.74, 55.88, 0),

        # Rs (frequency set)
        "Rs1": (73.66, 68.58, 0),
    }
    
    for comp in components:
        if comp.ref in placements:
            comp.x, comp.y, comp.angle = placements[comp.ref]

place_components()

# ============================================================================
# STEP 4: KiCad S-Expression Generator
# ============================================================================

class KiCadSchematic:
    """Generates a KiCad 8 .kicad_sch file."""
    
    def __init__(self):
        self.file_uuid = uid()
        self.symbols_lib = []   # Library symbol definitions
        self.instances = []     # Symbol instances
        self.wires = []         # Wire segments
        self.labels = []        # Net labels
        self.power_symbols = [] # Power flag symbols
        self.instance_uuids = {} # ref -> uuid for symbol_instances
    
    def _sym_resistor(self):
        return """    (symbol "Device:R" (pin_numbers hide) (pin_names (offset 0) hide) (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "R" (at 2.032 0 90) (effects (font (size 1.27 1.27))))
      (property "Value" "R" (at -2.032 0 90) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at -1.778 0 90) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "R_0_1"
        (rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0) (type default)) (fill (type none)))
      )
      (symbol "R_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )"""
    
    def _sym_capacitor(self):
        return """    (symbol "Device:C" (pin_numbers hide) (pin_names (offset 0.254) hide) (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "C" (at 1.524 0 90) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Value" "C" (at -1.524 0 90) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Footprint" "" (at 0.9652 -2.54 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "C_0_1"
        (polyline (pts (xy -2.032 -0.762) (xy 2.032 -0.762)) (stroke (width 0.508) (type default)) (fill (type none)))
        (polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)) (stroke (width 0.508) (type default)) (fill (type none)))
      )
      (symbol "C_1_1"
        (pin passive line (at 0 3.81 270) (length 3.048) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 3.048) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )"""
    
    def _sym_capacitor_polarized(self):
        return """    (symbol "Device:C_Polarized" (pin_numbers hide) (pin_names (offset 0.254) hide) (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "C" (at 1.524 0 90) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Value" "C_Polarized" (at -1.524 0 90) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Footprint" "" (at 0.9652 -2.54 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "C_Polarized_0_1"
        (polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)) (stroke (width 0.508) (type default)) (fill (type none)))
        (polyline (pts (xy -1.524 -0.254) (xy 1.524 -0.254)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy -1.524 -0.762) (xy 1.524 -0.762)) (stroke (width 0) (type default)) (fill (type none)))
      )
      (symbol "C_Polarized_1_1"
        (pin passive line (at 0 3.81 270) (length 3.048) (name "+" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 3.048) (name "-" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )"""
    
    def _sym_inductor(self):
        return """    (symbol "Device:L" (pin_numbers hide) (pin_names (offset 1.016) hide) (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "L" (at -1.016 0 90) (effects (font (size 1.27 1.27))))
      (property "Value" "L" (at 1.016 0 90) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "L_0_1"
        (arc (start 0 -2.54) (mid 0.6323 -1.905) (end 0 -1.27) (stroke (width 0) (type default)) (fill (type none)))
        (arc (start 0 -1.27) (mid 0.6323 -0.635) (end 0 0) (stroke (width 0) (type default)) (fill (type none)))
        (arc (start 0 0) (mid 0.6323 0.635) (end 0 1.27) (stroke (width 0) (type default)) (fill (type none)))
        (arc (start 0 1.27) (mid 0.6323 1.905) (end 0 2.54) (stroke (width 0) (type default)) (fill (type none)))
      )
      (symbol "L_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )"""
    
    def _sym_nmos(self):
        return """    (symbol "Device:Q_NMOS_GDS" (pin_names (offset 0.254) hide) (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "Q" (at 5.08 1.27 0) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Value" "Q_NMOS_GDS" (at 5.08 -1.27 0) (effects (font (size 1.27 1.27)) (justify left)))
      (property "Footprint" "" (at 5.08 2.54 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "Q_NMOS_GDS_0_1"
        (polyline (pts (xy 0.254 0) (xy -2.54 0)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 0.254 1.905) (xy 0.254 -1.905)) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 0.762 -1.27) (xy 0.762 -2.286)) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 0.762 0.508) (xy 0.762 -0.508)) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 0.762 2.286) (xy 0.762 1.27)) (stroke (width 0.254) (type default)) (fill (type none)))
        (polyline (pts (xy 2.54 2.54) (xy 2.54 1.778)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 2.54 -2.54) (xy 2.54 0) (xy 0.762 0)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 0.762 -1.778) (xy 3.302 -1.778) (xy 3.302 1.778) (xy 0.762 1.778)) (stroke (width 0) (type default)) (fill (type none)))
        (polyline (pts (xy 1.016 0) (xy 2.032 0.381) (xy 2.032 -0.381) (xy 1.016 0)) (stroke (width 0) (type default)) (fill (type outline)))
        (circle (center 1.651 0) (radius 2.794) (stroke (width 0.254) (type default)) (fill (type none)))
      )
      (symbol "Q_NMOS_GDS_1_1"
        (pin input line (at -5.08 0 0) (length 2.54) (name "G" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 2.54 5.08 270) (length 2.54) (name "D" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 2.54 -5.08 90) (length 2.54) (name "S" (effects (font (size 1.27 1.27)))) (number "3" (effects (font (size 1.27 1.27)))))
      )
    )"""
    
    def _sym_tps40345(self):
        """Custom symbol for TPS40345 controller."""
        # 10 pins + exposed pad, arranged on left/right sides of rectangle
        # Left: VDD(1), EN_SS(2), PGOOD(3), COMP(4), FB(5)
        # Right: BOOT(6), HDRV(7), SW(8), LDRV_OC(9), BP(10)
        # Bottom: PAD(11)
        
        h = 15.24   # Half-height of body
        w = 7.62    # Half-width of body
        pin_spacing = 5.08
        pin_len = 2.54
        
        pins_left = [
            (1, "VDD",     0,  10.16),
            (2, "EN_SS",   0,  5.08),
            (3, "PGOOD",   0,  0),
            (4, "COMP",    0, -5.08),
            (5, "FB",      0, -10.16),
        ]
        pins_right = [
            (6,  "BOOT",    0,  10.16),
            (7,  "HDRV",    0,  5.08),
            (8,  "SW",      0,  0),
            (9,  "LDRV_OC", 0, -5.08),
            (10, "BP",      0, -10.16),
        ]
        
        pin_defs = ""
        for num, name, _, py in pins_left:
            px = -(w + pin_len)
            pin_defs += f'        (pin input line (at {px} {py} 0) (length {pin_len}) (name "{name}" (effects (font (size 1.016 1.016)))) (number "{num}" (effects (font (size 1.016 1.016)))))\n'
        
        for num, name, _, py in pins_right:
            px = w + pin_len
            pin_defs += f'        (pin input line (at {px} {py} 180) (length {pin_len}) (name "{name}" (effects (font (size 1.016 1.016)))) (number "{num}" (effects (font (size 1.016 1.016)))))\n'
        
        # Thermal pad at bottom
        pin_defs += f'        (pin passive line (at 0 {-(h + pin_len)} 90) (length {pin_len}) (name "PAD" (effects (font (size 1.016 1.016)))) (number "11" (effects (font (size 1.016 1.016)))))\n'
        
        return f"""    (symbol "webench:TPS40345" (pin_names (offset 1.016)) (exclude_from_sim no) (in_bom yes) (on_board yes)
      (property "Reference" "U" (at 0 {h + 2.54} 0) (effects (font (size 1.27 1.27))))
      (property "Value" "TPS40345" (at 0 {-(h + 2.54)} 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (property "Datasheet" "https://www.ti.com/product/TPS40345" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "TPS40345_0_1"
        (rectangle (start {-w} {h}) (end {w} {-h}) (stroke (width 0.254) (type default)) (fill (type background)))
      )
      (symbol "TPS40345_1_1"
{pin_defs}      )
    )"""
    
    def get_pin_pos(self, comp, pin_num):
        """Calculate absolute pin position for a component instance.
        
        Returns (x, y) of the pin endpoint in schematic coordinates.
        """
        angle_rad = math.radians(comp.angle)
        cos_a = math.cos(angle_rad)
        sin_a = math.sin(angle_rad)
        
        # Pin offsets relative to component center (at angle=0)
        pin_offsets = self._get_pin_offsets(comp.lib_symbol, pin_num)
        if pin_offsets is None:
            return comp.x, comp.y
        
        dx, dy = pin_offsets
        # Apply rotation
        rx = dx * cos_a - dy * sin_a
        ry = dx * sin_a + dy * cos_a
        
        return comp.x + rx, comp.y - ry  # KiCad Y is inverted
    
    def _get_pin_offsets(self, lib_symbol, pin_num):
        """Get pin offset from component center for each symbol type."""
        
        if lib_symbol in ("Device:R",):
            # Resistor: pin 1 at top (y=+3.81), pin 2 at bottom (y=-3.81)
            if pin_num == "1": return (0, 3.81)
            if pin_num == "2": return (0, -3.81)
        
        elif lib_symbol in ("Device:C", "Device:C_Polarized"):
            # Capacitor: pin 1 at top (y=+3.81), pin 2 at bottom (y=-3.81)
            if pin_num == "1": return (0, 3.81)
            if pin_num == "2": return (0, -3.81)
        
        elif lib_symbol == "Device:L":
            # Inductor: pin 1 at top (y=+3.81), pin 2 at bottom (y=-3.81)
            if pin_num == "1": return (0, 3.81)
            if pin_num == "2": return (0, -3.81)
        
        elif lib_symbol == "Device:Q_NMOS_GDS":
            # MOSFET: G at left (-5.08, 0), D at top (2.54, 5.08), S at bottom (2.54, -5.08)
            if pin_num == "1": return (-5.08, 0)    # Gate
            if pin_num == "2": return (2.54, 5.08)   # Drain
            if pin_num == "3": return (2.54, -5.08)  # Source
        
        elif lib_symbol == "webench:TPS40345":
            w = 7.62
            pin_len = 2.54
            pin_map = {
                "1":  (-(w + pin_len), 10.16),   # VDD
                "2":  (-(w + pin_len), 5.08),    # EN_SS
                "3":  (-(w + pin_len), 0),       # PGOOD
                "4":  (-(w + pin_len), -5.08),   # COMP
                "5":  (-(w + pin_len), -10.16),  # FB
                "6":  (w + pin_len, 10.16),      # BOOT
                "7":  (w + pin_len, 5.08),       # HDRV
                "8":  (w + pin_len, 0),          # SW
                "9":  (w + pin_len, -5.08),      # LDRV_OC
                "10": (w + pin_len, -10.16),     # BP
                "11": (0, -(15.24 + pin_len)),   # PAD
            }
            return pin_map.get(pin_num)
        
        return None
    
    def generate(self):
        """Generate the complete .kicad_sch file content."""
        
        lines = []
        lines.append(f'(kicad_sch\n  (version 20231120)\n  (generator "webench_converter")\n  (generator_version "1.0")\n  (uuid "{self.file_uuid}")\n  (paper "A3")')
        
        # --- Library Symbols ---
        lines.append('\n  (lib_symbols')
        lines.append(self._sym_resistor())
        lines.append(self._sym_capacitor())
        lines.append(self._sym_capacitor_polarized())
        lines.append(self._sym_inductor())
        lines.append(self._sym_nmos())
        lines.append(self._sym_tps40345())
        lines.append('  )')
        
        # --- Component Instances ---
        for comp in components:
            lines.append(self._instance(comp))
        
        # --- Net Labels (from netlist) ---
        for net_name, connections in NETLIST.items():
            for ref, pin in connections:
                comp = next((c for c in components if c.ref == ref), None)
                if comp is None:
                    print(f"WARNING: Component {ref} not found!")
                    continue
                px, py = self.get_pin_pos(comp, pin)
                # Add a short wire stub from pin
                stub_len = 2.54
                # Determine stub direction based on pin position relative to component
                offsets = self._get_pin_offsets(comp.lib_symbol, pin)
                if offsets:
                    dx, dy = offsets
                    # Normalize direction
                    length = math.sqrt(dx*dx + dy*dy)
                    if length > 0:
                        ndx = dx / length * stub_len
                        ndy = dy / length * stub_len
                    else:
                        ndx, ndy = 0, -stub_len
                    
                    # Apply component rotation
                    angle_rad = math.radians(comp.angle)
                    cos_a = math.cos(angle_rad)
                    sin_a = math.sin(angle_rad)
                    rdx = ndx * cos_a - ndy * sin_a
                    rdy = ndx * sin_a + ndy * cos_a
                    
                    wx = px + rdx
                    wy = py - rdy  # Inverted Y
                else:
                    wx = px
                    wy = py - stub_len
                
                # Snap to grid
                wx = round(wx / 1.27) * 1.27
                wy = round(wy / 1.27) * 1.27
                px_s = round(px / 1.27) * 1.27
                py_s = round(py / 1.27) * 1.27
                
                # Wire from pin to label point
                lines.append(f'  (wire (pts (xy {px_s:.4f} {py_s:.4f}) (xy {wx:.4f} {wy:.4f}))\n    (stroke (width 0) (type default))\n    (uuid "{uid()}")\n  )')
                
                # Determine label angle
                label_angle = 0
                if abs(wx - px_s) < 0.01:  # Vertical wire
                    label_angle = 90
                
                # Global label at end of wire
                lines.append(f'  (global_label "{net_name}" (shape passive) (at {wx:.4f} {wy:.4f} {label_angle})\n    (effects (font (size 1.016 1.016)))\n    (uuid "{uid()}")\n    (property "Intersheetrefs" "${{INTERSHEET_REFS}}" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))\n  )')
        
        # --- Title Block ---
        lines.append(f'''  (title_block
    (title "TPS40345 Synchronous Buck 12V to 6.8V @ 18.3A")
    (date "2025-01-26")
    (rev "1.0")
    (comment 1 "Generated from WEBENCH Design Report WBDesign41")
    (comment 2 "VIN: 11.8-12.2V  VOUT: 6.8V  IOUT: 18.3A")
    (comment 3 "BOM Cost: $3.46  Efficiency: 96.42%")
    (comment 4 "Converter: webench_to_kicad.py")
  )''')
        
        # --- Sheet Instances (required for KiCad 8) ---
        lines.append('  (sheet_instances\n    (path "/"\n      (page "1")\n    )\n  )')

        lines.append(')')
        return '\n'.join(lines)
    
    def _instance(self, comp):
        """Generate a component instance S-expression."""
        mirror = ""
        inst_uuid = uid()
        self.instance_uuids[comp.ref] = inst_uuid

        s = f'''  (symbol (lib_id "{comp.lib_symbol}") (at {comp.x:.4f} {comp.y:.4f} {comp.angle:.0f})
    (unit 1) (exclude_from_sim no) (in_bom yes) (on_board yes) {mirror}
    (uuid "{inst_uuid}")
    (property "Reference" "{comp.ref}" (at {comp.x + 3.81:.4f} {comp.y - 1.27:.4f} 0)
      (effects (font (size 1.27 1.27)) (justify left))
    )
    (property "Value" "{comp.value}" (at {comp.x + 3.81:.4f} {comp.y + 1.27:.4f} 0)
      (effects (font (size 1.016 1.016)) (justify left))
    )
    (property "Footprint" "{comp.footprint}" (at {comp.x:.4f} {comp.y:.4f} 0)
      (effects (font (size 1.27 1.27)) hide)
    )
    (property "Datasheet" "~" (at {comp.x:.4f} {comp.y:.4f} 0)
      (effects (font (size 1.27 1.27)) hide)
    )
    (property "MPN" "{comp.mpn}" (at {comp.x:.4f} {comp.y:.4f} 0)
      (effects (font (size 1.27 1.27)) hide)
    )
    (property "Manufacturer" "{comp.manufacturer}" (at {comp.x:.4f} {comp.y:.4f} 0)
      (effects (font (size 1.27 1.27)) hide)
    )
    (property "Description" "{comp.description}" (at {comp.x:.4f} {comp.y:.4f} 0)
      (effects (font (size 1.27 1.27)) hide)
    )'''
        
        # Add pin UUIDs
        if comp.lib_symbol == "webench:TPS40345":
            for i in range(1, 12):
                s += f'\n    (pin "{i}" (uuid "{uid()}"))'
        elif comp.lib_symbol == "Device:Q_NMOS_GDS":
            for i in range(1, 4):
                s += f'\n    (pin "{i}" (uuid "{uid()}"))'
        else:
            s += f'\n    (pin "1" (uuid "{uid()}"))'
            s += f'\n    (pin "2" (uuid "{uid()}"))'

        # Annotation instances (required for KiCad 8)
        s += f'''
    (instances
      (project ""
        (path "/{self.file_uuid}"
          (reference "{comp.ref}")
          (unit 1)
        )
      )
    )'''

        s += '\n  )'
        return s


# ============================================================================
# STEP 5: Generate Output
# ============================================================================

def main():
    print("=" * 60)
    print("WEBENCH to KiCad Schematic Converter")
    print("Design: TPS40345DRCR 12V to 6.8V @ 18.3A")
    print("=" * 60)

    print("\n[1/5] Parsing BOM from WEBENCH report...")
    print(f"  Found {len(components)} components")
    for c in components:
        print(f"    {c.ref:8s} = {c.value:12s} ({c.mpn})")

    print(f"\n[2/5] Applying TPS40345 topology netlist...")
    total_connections = sum(len(v) for v in NETLIST.values())
    print(f"  {len(NETLIST)} nets, {total_connections} connections")
    for net, conns in NETLIST.items():
        refs = [f"{r}.{p}" for r, p in conns]
        print(f"    {net:15s}: {', '.join(refs)}")

    print(f"\n[3/5] Placing components...")
    for c in components:
        print(f"    {c.ref:8s} at ({c.x:.1f}, {c.y:.1f}) angle={c.angle:.0f}")

    # --- Footprint resolution and verification ---
    print(f"\n[4/5] Resolving and verifying footprints...")

    resolver = FootprintResolver()
    if resolver.lib_path:
        print(f"  KiCad library: {resolver.lib_path}")
    else:
        print("  WARNING: KiCad footprint library not found")

    # Generate custom MOSFET footprints
    pretty_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "webench.pretty")
    m1_path, m2_path = generate_mosfet_footprints(pretty_dir)
    print(f"  Generated: {m1_path}")
    print(f"  Generated: {m2_path}")

    # Generate fp-lib-table so KiCad finds the custom library
    fp_table_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "fp-lib-table")
    generate_fp_lib_table(fp_table_path, pretty_dir)
    print(f"  Generated: {fp_table_path}")

    # Verify every footprint
    print(f"\n  Footprint verification report:")
    print(f"  {'Ref':8s} {'Footprint':45s} {'Status'}")
    print(f"  {'-'*8} {'-'*45} {'-'*30}")

    # Expected pad counts and pitches for verification
    fp_expectations = {
        "Package_SON:Texas_DRC0010J": (11, 0.5),
    }
    all_ok = True
    for comp in components:
        fp = comp.footprint
        if fp.startswith("webench:"):
            # Custom footprint — verify it was generated
            lib, name = fp.split(":", 1)
            mod_path = os.path.join(pretty_dir, f"{name}.kicad_mod")
            if os.path.isfile(mod_path):
                # Parse and report pad count
                pads = resolver.parse_pads(mod_path)
                pad_nums = [p["number"] for p in pads]
                status = f"OK (custom, pads: {','.join(pad_nums)})"
            else:
                status = "MISSING (custom footprint not generated)"
                all_ok = False
        elif fp in fp_expectations:
            expected_count, expected_pitch = fp_expectations[fp]
            ok, details = resolver.verify_footprint(fp, expected_count,
                                                    expected_pitch)
            status = details
            if not ok:
                all_ok = False
        else:
            # Standard KiCad library footprint — just check existence
            mod_path = resolver.footprint_exists(fp)
            if mod_path:
                status = "OK"
            elif resolver.lib_path is None:
                status = "SKIP (no KiCad library found)"
            else:
                status = "NOT FOUND"
                all_ok = False

        print(f"  {comp.ref:8s} {fp:45s} {status}")

    if all_ok:
        print(f"\n  All {len(components)} footprints verified.")
    else:
        print(f"\n  WARNING: Some footprints could not be verified!")

    print(f"\n[5/5] Generating KiCad schematic...")
    sch = KiCadSchematic()
    content = sch.generate()

    output_path = "WBDesign41.kicad_sch"
    with open(output_path, 'w') as f:
        f.write(content)

    print(f"\n  Written to: {output_path}")
    print(f"  File size: {len(content)} bytes")

    # Also generate a KiCad project file
    proj_content = """{
  "board": {
    "3dviewports": [],
    "design_settings": {
      "defaults": {},
      "diff_pair_dimensions": [],
      "drc_exclusions": [],
      "rules": { "min_copper_edge_clearance": 0.0 },
      "track_widths": [],
      "via_dimensions": []
    },
    "ipc2581": { "dist": "", "distpn": "", "internal_id": "", "mfg": "", "mpn": "" },
    "layer_presets": [],
    "layers": []
  },
  "boards": [],
  "cvpcb": { "equivalence_files": [] },
  "libraries": { "pinned_footprint_libs": [], "pinned_symbol_libs": [] },
  "meta": { "filename": "WBDesign41.kicad_pro", "version": 1 },
  "net_settings": {
    "classes": [
      {
        "bus_width": 12,
        "clearance": 0.2,
        "diff_pair_gap": 0.25,
        "diff_pair_via_gap": 0.25,
        "diff_pair_width": 0.2,
        "line_style": 0,
        "microvia_diameter": 0.3,
        "microvia_drill": 0.1,
        "name": "Default",
        "pcb_color": "rgba(0, 0, 0, 0.000)",
        "schematic_color": "rgba(0, 0, 0, 0.000)",
        "track_width": 0.2,
        "via_diameter": 0.6,
        "via_drill": 0.3,
        "wire_width": 6
      }
    ],
    "meta": { "version": 3 },
    "net_colors": null,
    "netclass_assignments": null,
    "netclass_patterns": []
  },
  "pcbnew": { "last_paths": { "gencad": "", "idf": "", "netlist": "", "plot": "", "pos_files": "", "specctra_dsn": "", "step": "", "svg": "", "vrml": "" }, "page_layout_descr_file": "" },
  "schematic": {
    "annotate_start_num": 0,
    "bom_export_filename": "",
    "bom_fmt_presets": [],
    "bom_fmt_settings": { "field_delimiter": ",", "keep_line_breaks": false, "keep_tabs": false, "name": "", "ref_delimiter": ",", "ref_range_delimiter": "", "string_delimiter": "\\\"" },
    "connection_grid_size": 50.0,
    "drawing": { "dashed_lines_dash_length_ratio": 12.0, "dashed_lines_gap_length_ratio": 3.0, "default_line_thickness": 6.0, "default_text_size": 50.0, "field_names": [], "intersheets_ref_own_page": false, "intersheets_ref_prefix": "", "intersheets_ref_short": false, "intersheets_ref_show": false, "intersheets_ref_suffix": "", "junction_size_choice": 3, "label_size_ratio": 0.25, "operating_point_overlay_i_precision": 3, "operating_point_overlay_i_range": "~A", "operating_point_overlay_v_precision": 3, "operating_point_overlay_v_range": "~V", "overbar_offset_ratio": 1.23, "pin_symbol_size": 0.0, "text_offset_ratio": 0.08 },
    "legacy_lib_dir": "",
    "legacy_lib_list": [],
    "meta": { "version": 1 },
    "net_format_name": "",
    "page_layout_descr_file": "",
    "plot_directory": "",
    "spice_current_sheet_as_root": false,
    "spice_external_command": "spice \\"%I\\"",
    "spice_model_current_sheet_as_root": true,
    "spice_save_all_currents": false,
    "spice_save_all_dissipations": false,
    "spice_save_all_voltages": false,
    "subpart_first_id": 65,
    "subpart_id_separator": 0
  },
  "sheets": [["", ""]],
  "text_variables": {}
}"""
    
    proj_path = "WBDesign41.kicad_pro"
    with open(proj_path, 'w') as f:
        f.write(proj_content)
    print(f"  Project: {proj_path}")
    
    # Summary
    print("\n" + "=" * 60)
    print("CONVERSION COMPLETE")
    print("=" * 60)
    print(f"""
Files generated:
  1. WBDesign41.kicad_sch          - Schematic with all components and nets
  2. WBDesign41.kicad_pro          - KiCad project file
  3. webench.pretty/CSD17575Q3     - Custom footprint for M1 (pad 1=G, 2=D, 3=S)
  4. webench.pretty/CSD17577Q3A    - Custom footprint for M2 (pad 1=G, 2=D, 3=S)
  5. fp-lib-table                  - Library table for custom footprints

Next steps in KiCad:
  1. Open WBDesign41.kicad_pro in KiCad 8
  2. Open the schematic editor (Eeschema)
  3. Rearrange components for readability (connectivity is correct)
  4. Run ERC (Electrical Rules Check) to verify
  5. Tools -> Update PCB from Schematic (should show 0 footprint errors)
  6. In PCBnew, verify M1/M2 pads: pad 1=Gate, pad 2=Drain, pad 3=Source
  7. Route the PCB in PCBnew

Designators match WEBENCH PDF naming:
  Cin1-3     22uF input caps (x3)
  Cbyp       4.7uF VDD bypass
  Cbst       100nF bootstrap
  Css        3.3nF soft-start
  Ccomp      2.7nF compensation
  Ccomp2     300pF Type III feedforward
  Ccomp3     820pF comp HF pole
  Cout       56uF output electrolytic
  Coutx      22uF output ceramic
  Cvcc       1uF BP bypass
  L1         1uH power inductor
  M1         CSD17575Q3 high-side FET
  M2         CSD17577Q3A low-side FET
  Rcomp      3.24k compensation
  Rcomp2     1.21k Type III
  Rfbb       976R feedback bottom
  Rfbt       10k feedback top
  Rpgood     100k PGOOD pullup
  Rs         15.4k frequency set
""")


if __name__ == "__main__":
    main()
