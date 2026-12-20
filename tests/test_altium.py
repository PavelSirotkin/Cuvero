"""Stage 9: Altium Designer boards (.PcbDoc) opened as new projects."""

import unittest
import unittest.mock
from collections import Counter
from pathlib import Path
from struct import pack
from tempfile import TemporaryDirectory

import core
from core.altium import AltiumError, Conversion, convert, convert_file
from core.cfb import CfbError, CompoundFile
from tests.ui_base import ROOT, WindowTestCase
from ui.importers import board_from_conversion

ALTIUM = ROOT / "Samples" / "Altium"
CARRIAGE = ALTIUM / "Carriage_LAS_DRV_NOflip_LasPointer.PcbDoc"
BOARD = ALTIUM / "Board.PcbDoc"
SAMPLES = sorted(ALTIUM.glob("*.PcbDoc")) if ALTIUM.exists() else []


class Container(unittest.TestCase):
    def test_not_a_compound_file(self):
        with self.assertRaises(CfbError):
            CompoundFile(b"PK\x03\x04 not ole")
        with self.assertRaises(AltiumError):
            convert(b"nothing at all")

    @unittest.skipUnless(SAMPLES, "no Altium samples")
    def test_streams(self):
        cfb = CompoundFile(SAMPLES[0].read_bytes())
        for name in ("Board6/Data", "Pads6/Data", "Tracks6/Data", "Components6/Data"):
            self.assertTrue(cfb.has(name), name)
        self.assertEqual(len(cfb.stream("Pads6/Header")), 4)


@unittest.skipUnless(CARRIAGE.exists(), "no Altium sample")
class Carriage(unittest.TestCase):
    conversion: Conversion
    board: core.Board
    wires: int

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        cls.conversion = convert_file(CARRIAGE)
        cls.board, cls.wires = board_from_conversion(cls.conversion)

    def test_size_and_contour(self):
        self.assertAlmostEqual(self.conversion.width, 54.0, delta=0.5)
        self.assertAlmostEqual(self.conversion.height, 74.1, delta=0.5)
        self.assertTrue(any(obj.layer == 7 for obj in self.board.elements))

    def test_objects(self):
        kinds = Counter(obj.kind for obj in self.board.elements)
        self.assertGreater(kinds[core.SMD], 100)
        self.assertGreater(kinds[core.THT], 70)  # pads and vias
        self.assertGreater(kinds[core.LINE], 50)
        self.assertGreater(kinds[core.POLYGON], 5)  # poured copper
        self.assertEqual(len(self.conversion.nets), len(self.board.elements))

    def test_components_and_labels(self):
        infos = core.components_of(self.board)
        names = {info.name for info in infos}
        self.assertIn("R16", names)
        self.assertGreater(len(infos), 30)
        packages = {info.package for info in infos}
        self.assertIn("R0603", packages)

    def test_routed_board_has_no_air_wires(self):
        self.assertEqual(self.wires, 0)

    def test_report(self):
        self.assertTrue(any("SMD" in text for text in self.conversion.report))

    def test_saves_as_lay6(self):
        data = core.serialize(core.new_project(self.board))
        again = core.parse_project(data).boards[0]
        self.assertEqual(len(again.elements), len(self.board.elements))


@unittest.skipUnless(BOARD.exists(), "no Altium sample")
class SingleSided(unittest.TestCase):
    def test_bottom_only_pads(self):
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        conversion = convert_file(BOARD)
        board, wires = board_from_conversion(conversion)
        bottom = [o for o in board.elements if o.kind == core.THT and o.layer == 3]
        self.assertGreater(len(bottom), 50)
        self.assertLess(wires, 10)


@unittest.skipUnless(CARRIAGE.exists(), "no Altium sample")
class Opening(WindowTestCase):
    def test_open_as_new_project(self):
        w = self.window
        self.assertTrue(w.open_path(CARRIAGE))
        w.import_report.close()
        self.assertIsNone(w.path)
        self.assertTrue(w.is_modified())
        self.assertIn("импорт", w.windowTitle())
        self.assertEqual(w.boards[0].name, CARRIAGE.stem)
        saved = Path(self.temp.name) / "carriage.lay6"
        w.save_to(saved)
        self.assertEqual(w.path, saved)
        self.assertFalse(w.is_modified())
        self.assertNotIn("импорт", w.windowTitle())
        self.assertEqual(
            len(core.parse_project(saved.read_bytes()).boards[0].elements),
            len(w.boards[0].elements),
        )

    def test_broken_file(self):
        w = self.window
        bad = Path(self.temp.name) / "broken.PcbDoc"
        bad.write_bytes(b"not a board")
        with unittest.mock.patch("ui.file_actions.QMessageBox.warning") as warned:
            self.assertFalse(w.open_path(bad))
        warned.assert_called_once()


GERBERS = ALTIUM / "gerber"
# (sample, Gerber folder, [(our layer, Altium layer, largest missed share of Altium's area)])
COMPARED = [
    (
        BOARD,
        "Board",
        [
            ("copper_top", "Copper_Signal_Top", 0.005),
            ("copper_bottom", "Copper_Signal_Bot", 0.005),
            ("soldermask_bottom", "Soldermask_Bot", 0.12),  # bare holes' openings
        ],
    ),
    (
        CARRIAGE,
        "Carriage",
        [
            ("copper_top", "Copper_Signal_Top", 0.01),
            ("copper_bottom", "Copper_Signal_Bot", 0.015),  # vias without a ring
        ],
    ),
    (
        ALTIUM / "HLDI_G431RxT6_CH334R_EXT_Ldrw.PcbDoc",
        "HLDI",
        [
            ("copper_top", "Copper_Signal_Top", 0.005),
            ("copper_bottom", "Copper_Signal_Bot", 0.005),
        ],
    ),
]


def _bounds(g):
    xs = [x for p in g.primitives for x, _ in p.points]
    ys = [y for p in g.primitives for _, y in p.points]
    return min(xs), min(ys), max(xs), max(ys)


@unittest.skipUnless(GERBERS.exists(), "no Gerber output of Altium")
class AgainstAltiumGerber(unittest.TestCase):
    """Our Gerber of each converted board against the Gerber Altium wrote for it."""

    def test_copper_and_mask(self):
        from PySide6.QtWidgets import QApplication

        from core import gerber, gerber_read
        from tests.gerber_image import render

        QApplication.instance() or QApplication([])
        options = gerber.GerberOptions(mask_pads=0.1016, mask_smd=0.1016, mask_other=0.1016)
        for source, folder_name, layers in COMPARED:
            folder = GERBERS / folder_name
            if not (source.exists() and folder.exists()):
                continue
            board, _ = board_from_conversion(convert_file(source))
            # Line both up by the board contour, or by the top copper without one.
            profile = list(folder.glob("*_Profile.gbr"))
            if profile:
                theirs = gerber_read.parse(profile[0].read_text())
                ours = gerber_read.parse(gerber.layer_gerber(board, "outline", options))
            else:
                theirs = gerber_read.parse(next(folder.glob("*_Copper_Signal_Top.gbr")).read_text())
                ours = gerber_read.parse(gerber.layer_gerber(board, "copper_top", options))
            tb, ob = _bounds(theirs), _bounds(ours)
            dx, dy = ob[0] - tb[0], ob[1] - tb[1]
            area = (tb[0] - 1, tb[1] - 1, tb[2] - tb[0] + 2, tb[3] - tb[1] + 2)
            for ending, name, missing in layers:
                with self.subTest(board=folder_name, layer=ending):
                    text = next(folder.glob(f"*_{name}.gbr")).read_text()
                    a = render(gerber_read.parse(text), *area, 8)
                    layer = gerber_read.parse(gerber.layer_gerber(board, ending, options))
                    b = render(layer, area[0] + dx, area[1] + dy, area[2], area[3], 8)
                    da, db = bytes(a.constBits()), bytes(b.constBits())
                    dark = sum(1 for p in da if p > 127)
                    only_theirs = sum(1 for p, q in zip(da, db, strict=True) if p > 127 >= q)
                    only_ours = sum(1 for p, q in zip(da, db, strict=True) if q > 127 >= p)
                    self.assertLess(only_theirs / dark, missing)
                    self.assertLess(only_ours / dark, 0.01)

    @unittest.skipUnless(BOARD.exists(), "no Altium sample")
    def test_vias_are_tented(self):
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        board, _ = board_from_conversion(convert_file(BOARD))
        vias = [o for o in board.elements if o.kind == core.THT and o.plated and o.layer == 1]
        self.assertTrue(vias)
        self.assertFalse(any(o.soldermask for o in vias if o.inner < 0.5))


class TextSizes(unittest.TestCase):
    """Letters as tall as Altium's (measured on the Gerber that Altium wrote)."""

    @staticmethod
    def height(line: str) -> float:
        return int(line.split("HEIGHT=")[1].split(",")[0]) / 10000

    def test_stroke_text(self):
        from core.altium import _text_line

        # Altium: 1.52 mm text with 0.25 mm strokes has 1.77 mm tall letters.
        line = _text_line("TEXT", 2, "0/0", 1.52, 0.25, 0.0, False, "MD3")
        self.assertAlmostEqual(self.height(line) * 1.05, 1.77, places=2)
        self.assertNotIn("STYLE", line)

    def test_truetype_text(self):
        from core.altium import _text_line

        # Altium: capitals of a 1.65 mm TrueType text are 1.08 mm tall.
        line = _text_line("TEXT", 2, "0/0", 1.65, 0.25, 0.0, False, "ABC", truetype=True)
        self.assertAlmostEqual(self.height(line), 1.08, places=2)
        self.assertIn("STYLE=2", line)


def _mm_u(mm: float) -> int:
    return round(mm / 2.54e-6)


def _props_stream(records: list[dict[str, str]]) -> bytes:
    out = bytearray()
    for rec in records:
        raw = ("|" + "|".join(f"{k}={v}" for k, v in rec.items())).encode("cp1251") + b"\0"
        out += pack("<I", len(raw)) + raw
    return bytes(out)


def _outline_props(x1: float, y1: float, x2: float, y2: float) -> dict[str, str]:
    pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]
    rec: dict[str, str] = {"ORIGINX": "0mil", "ORIGINY": "0mil"}
    for i, (x, y) in enumerate(pts):
        rec[f"KIND{i}"] = "0"
        rec[f"VX{i}"] = f"{x}mm"
        rec[f"VY{i}"] = f"{y}mm"
    return rec


def _rec(kind: int, *parts: bytes) -> bytes:
    out = bytearray([kind])
    for part in parts:
        out += pack("<I", len(part)) + part
    return bytes(out)


def _track_rec(
    layer: int,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    width: float,
    net: int = 0xFFFF,
    comp: int = 0xFFFF,
) -> bytes:
    body = bytearray(40)
    body[0] = layer
    body[3:9] = pack("<3H", net, 0xFFFF, comp)
    body[13:33] = pack("<5i", _mm_u(x1), _mm_u(y1), _mm_u(x2), _mm_u(y2), _mm_u(width))
    return _rec(4, bytes(body))


def _arc_rec(
    layer: int,
    cx: float,
    cy: float,
    r: float,
    sa: float,
    ea: float,
    width: float,
) -> bytes:
    body = bytearray(50)
    body[0] = layer
    body[7:9] = pack("<H", 0xFFFF)
    body[13:25] = pack("<3i", _mm_u(cx), _mm_u(cy), _mm_u(r))
    body[25:41] = pack("<2d", sa, ea)
    body[41:45] = pack("<i", _mm_u(width))
    return _rec(1, bytes(body))


def _pad_rec(
    layer: int,
    x: float,
    y: float,
    w: float,
    h: float,
    hole: float = 0.0,
    shape: int = 2,
    direction: float = 0.0,
    net: int = 0xFFFF,
    comp: int = 0xFFFF,
) -> bytes:
    body = bytearray(110)
    body[0] = layer
    body[3:5] = pack("<H", net)
    body[7:9] = pack("<H", comp)
    body[13:29] = pack("<4i", _mm_u(x), _mm_u(y), _mm_u(w), _mm_u(h))
    body[37:45] = pack("<2i", _mm_u(w), _mm_u(h))
    body[45:49] = pack("<i", _mm_u(hole))
    body[49] = shape
    body[52:60] = pack("<d", direction)
    body[60] = 1
    return _rec(2, b"", b"", b"", b"", bytes(body), b"")


def _text_rec(
    layer: int,
    x: float,
    y: float,
    text: str,
    height: float = 1.0,
    rotation: float = 0.0,
    mirrored: bool = False,
) -> bytes:
    body = bytearray(48)
    body[0] = layer
    body[7:9] = pack("<H", 0xFFFF)
    body[13:25] = pack("<3i", _mm_u(x), _mm_u(y), _mm_u(height))
    body[27:35] = pack("<d", rotation)
    body[35] = 1 if mirrored else 0
    body[36:40] = pack("<i", _mm_u(0.15))
    raw = text.encode("cp1251")
    return _rec(5, bytes(body), bytes([len(raw)]) + raw)


def _write_cfb(streams: dict[str, bytes]) -> bytes:
    """Minimal OLE2 v3 compound file writer (512-byte sectors, cutoff=0)."""
    sec_size = 512
    free, end, no_stream = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFF
    storages: dict[str, dict[str, int]] = {"": {}}
    entries: list[list] = [["Root Entry", 5, no_stream, no_stream, no_stream, end, 0]]

    def ensure_storage(parts: list[str]) -> str:
        key = ""
        for part in parts:
            nxt = f"{key}/{part}" if key else part
            if nxt not in storages:
                idx = len(entries)
                entries.append([part, 1, no_stream, no_stream, no_stream, 0, 0])
                storages[key][part] = idx
                storages[nxt] = {}
            key = nxt
        return key

    data_sectors: list[bytes] = []
    fat: list[int] = []

    for path, content in streams.items():
        parts = path.split("/")
        parent = ensure_storage(parts[:-1])
        if content:
            start = len(data_sectors)
            chunks = [content[i : i + sec_size] for i in range(0, len(content), sec_size)]
            for i, chunk in enumerate(chunks):
                data_sectors.append(chunk.ljust(sec_size, b"\0"))
                fat.append(start + i + 1 if i + 1 < len(chunks) else end)
        else:
            start = end
        idx = len(entries)
        entries.append([parts[-1], 2, no_stream, no_stream, no_stream, start, len(content)])
        storages[parent][parts[-1]] = idx

    def link_siblings(children: dict[str, int]) -> int:
        if not children:
            return no_stream
        ordered = [children[k] for k in sorted(children)]
        for i in range(len(ordered) - 1):
            entries[ordered[i]][3] = ordered[i + 1]
        return ordered[0]

    entries[0][4] = link_siblings(storages[""])
    for key, children in storages.items():
        if key == "":
            continue
        parts = key.split("/")
        parent = "/".join(parts[:-1])
        entries[storages[parent][parts[-1]]][4] = link_siblings(children)

    dir_bytes = bytearray()
    for name, kind, left, right, child, start, size in entries:
        encoded = (name + "\0").encode("utf-16-le")
        entry = bytearray(128)
        entry[: len(encoded)] = encoded
        entry[64:66] = pack("<H", len(encoded))
        entry[66] = kind
        entry[67] = 1  # black node
        entry[68:80] = pack("<3I", left, right, child)
        entry[116:128] = pack("<IQ", start, size)
        dir_bytes += entry

    dir_start = len(data_sectors)
    dir_chunks = [bytes(dir_bytes[i : i + sec_size]) for i in range(0, len(dir_bytes), sec_size)]
    for i, chunk in enumerate(dir_chunks):
        data_sectors.append(chunk.ljust(sec_size, b"\0"))
        fat.append(dir_start + i + 1 if i + 1 < len(dir_chunks) else end)

    fat_per_sec = sec_size // 4
    fat_sectors: list[int] = []
    # Reserve FAT sectors themselves (FAT fits in a single sector for small test files).
    while True:
        needed = (len(fat) + len(fat_sectors) + fat_per_sec - 1) // fat_per_sec
        if needed == len(fat_sectors):
            break
        fat_sectors.append(len(data_sectors) + len(fat_sectors))
    fat_entries = fat + [0xFFFFFFFD] * len(fat_sectors)
    while len(fat_entries) < len(fat_sectors) * fat_per_sec:
        fat_entries.append(free)
    for i in range(len(fat_sectors)):
        words = fat_entries[i * fat_per_sec : (i + 1) * fat_per_sec]
        data_sectors.append(pack(f"<{fat_per_sec}I", *words))

    header = bytearray(sec_size)
    header[:8] = bytes.fromhex("d0cf11e0a1b11ae1")
    header[24:28] = pack("<HH", 0x003E, 0x0003)  # minor, major v3
    header[28:30] = pack("<H", 0xFFFE)  # little-endian
    header[30:34] = pack("<HH", 9, 6)  # 512B sector, 64B mini
    header[44:76] = pack(
        "<IIIIIIII",
        len(fat_sectors),
        dir_start,
        0,
        0,  # cutoff = 0 so every stream lives in regular sectors
        end,
        0,
        end,
        0,
    )
    difat = fat_sectors + [free] * (109 - len(fat_sectors))
    header[76:512] = pack("<109I", *difat)
    return bytes(header) + b"".join(data_sectors)


class EmbeddedBoards(unittest.TestCase):
    @staticmethod
    def _to_board(conv: Conversion) -> tuple[core.Board, int]:
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        return board_from_conversion(conv)

    def test_panel_with_embedded_array(self):
        child = _write_cfb(
            {
                "Board6/Data": _props_stream([_outline_props(10, 5, 30, 20)]),
                "Nets6/Data": _props_stream([{"NAME": "GND"}]),
                "Components6/Data": _props_stream(
                    [
                        {
                            "SOURCEDESIGNATOR": "R1",
                            "PATTERN": "R0603",
                            "LAYER": "TOP",
                            "X": "15mm",
                            "Y": "10mm",
                        }
                    ]
                ),
                "Pads6/Data": _pad_rec(1, 12, 10, 1.5, 1.0, net=0, comp=0)
                + _pad_rec(1, 18, 10, 1.5, 1.0, net=0, comp=0),
                "Tracks6/Data": _track_rec(1, 12, 10, 18, 10, 0.3, net=0, comp=0),
                "Texts6/Data": _text_rec(33, 15, 12, "TOP"),
            }
        )
        panel = _write_cfb(
            {
                "Board6/Data": _props_stream([_outline_props(0, 0, 60, 40)]),
                "EmbeddedBoards6/Data": _props_stream(
                    [
                        {
                            "DOCUMENTPATH": "child.PcbDoc",
                            "X": "5mm",
                            "Y": "2mm",
                            "ROWCOUNT": "2",
                            "COLCOUNT": "2",
                            "COLSPACING": "25mm",
                            "ROWSPACING": "18mm",
                            "ROTATION": " 0.00000000000000E+0000",
                            "MIRROR": "FALSE",
                            "ORIGINMODE": "1",
                            "ISVIEWPORT": "FALSE",
                        }
                    ]
                ),
            }
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "child.PcbDoc").write_bytes(child)
            panel_path = root / "panel.PcbDoc"
            panel_path.write_bytes(panel)
            conv = convert_file(panel_path)
        board, wires = self._to_board(conv)
        smds = [o for o in board.elements if o.kind == core.SMD]
        comps = core.components_of(board)
        self.assertEqual(len(smds), 8)
        self.assertEqual(len(comps), 4)
        self.assertEqual(wires, 0)
        # Panel frame: left=-2, top=42 (board Y = altium_y - top).
        expected = {
            (round(5 + (px - 10) + c * 25 + 2, 2), round((2 + (10 - 5) + r * 18) - 42, 2))
            for r in range(2)
            for c in range(2)
            for px in (12, 18)
        }
        actual = {(round(core.centre_of(o)[0], 2), round(core.centre_of(o)[1], 2)) for o in smds}
        self.assertEqual(actual, expected)

    def test_embedded_rotation_and_mirror(self):
        child = _write_cfb(
            {
                "Board6/Data": _props_stream([_outline_props(0, 0, 20, 10)]),
                "Pads6/Data": _pad_rec(1, 3, 2, 2.0, 1.0),
                "Arcs6/Data": _arc_rec(1, 5, 2, 1.5, 0.0, 90.0, 0.2),
                "Texts6/Data": _text_rec(33, 4, 2, "AB", rotation=10.0, mirrored=False),
            }
        )
        panel = _write_cfb(
            {
                "Board6/Data": _props_stream([_outline_props(0, 0, 40, 40)]),
                "EmbeddedBoards6/Data": _props_stream(
                    [
                        {
                            "DOCUMENTPATH": "child.PcbDoc",
                            "X": "20mm",
                            "Y": "10mm",
                            "ROWCOUNT": "1",
                            "COLCOUNT": "1",
                            "ROTATION": "90",
                            "MIRROR": "TRUE",
                            "ORIGINMODE": "0",
                            "ISVIEWPORT": "FALSE",
                        }
                    ]
                ),
            }
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "child.PcbDoc").write_bytes(child)
            panel_path = root / "panel.PcbDoc"
            panel_path.write_bytes(panel)
            conv = convert_file(panel_path)
        board, _ = self._to_board(conv)
        # Mirror (x -> -x), then rotate 90° CCW: (x, y) -> (-y, -x) + (20, 10).
        # Frame: left=-2, top=42; board_y = altium_y - top.
        smds = [o for o in board.elements if o.kind == core.SMD]
        self.assertEqual(len(smds), 1)
        self.assertEqual(smds[0].layer, 3)  # Top flipped to Bottom (C2)
        sx, sy = core.centre_of(smds[0])
        self.assertAlmostEqual(sx, 18.0 + 2, places=2)
        self.assertAlmostEqual(sy, 7.0 - 42, places=2)

        texts = [o for o in board.elements if o.kind == core.STROKE_TEXT]
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].layer, 4)  # Top Overlay flipped to Bottom Overlay (S2)
        self.assertTrue(texts[0].mirror_x)
        # text(): new_deg = (-10 + 90) % 360 = 80 CCW -> Text-IO CW = (-80) % 360 = 280
        self.assertEqual(texts[0].rotation, 280)
        self.assertAlmostEqual(texts[0].x, 18.0 + 2, places=2)
        self.assertAlmostEqual(texts[0].y, 6.0 - 42, places=2)

        arcs = [o for o in board.elements if o.kind == core.CIRCLE]
        self.assertEqual(len(arcs), 1)
        self.assertEqual(arcs[0].layer, 3)
        self.assertAlmostEqual(arcs[0].x, 18.0 + 2, places=2)
        self.assertAlmostEqual(arcs[0].y, 5.0 - 42, places=2)
        # arc(0, 90) with mirror + rot 90: (180-90+90, 180-0+90) = (180, 270)
        self.assertEqual(round(arcs[0].start / 1000), 180)

    def test_missing_embedded_board_reported(self):
        panel = _write_cfb(
            {
                "Board6/Data": _props_stream([_outline_props(0, 0, 50, 30)]),
                "EmbeddedBoards6/Data": _props_stream(
                    [{"DOCUMENTPATH": "..\\missing\\missing.PcbDoc", "X": "0mm", "Y": "0mm"}]
                ),
            }
        )
        with TemporaryDirectory() as tmp:
            panel_path = Path(tmp) / "panel.PcbDoc"
            panel_path.write_bytes(panel)
            conv_file = convert_file(panel_path)
        self.assertTrue(any("missing.PcbDoc" in msg for msg in conv_file.report))
        self.assertAlmostEqual(conv_file.width, 54.0, delta=0.1)
        self.assertAlmostEqual(conv_file.height, 34.0, delta=0.1)

        conv_mem = convert(panel, "panel")
        self.assertTrue(any("missing.PcbDoc" in msg for msg in conv_mem.report))

    def test_cyclic_embedded_board_stops(self):
        a_bytes = _write_cfb(
            {
                "Board6/Data": _props_stream([_outline_props(0, 0, 20, 20)]),
                "EmbeddedBoards6/Data": _props_stream(
                    [{"DOCUMENTPATH": "b.PcbDoc", "X": "0mm", "Y": "0mm"}]
                ),
            }
        )
        b_bytes = _write_cfb(
            {
                "Board6/Data": _props_stream([_outline_props(0, 0, 10, 10)]),
                "EmbeddedBoards6/Data": _props_stream(
                    [{"DOCUMENTPATH": "a.PcbDoc", "X": "0mm", "Y": "0mm"}]
                ),
            }
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.PcbDoc").write_bytes(a_bytes)
            (root / "b.PcbDoc").write_bytes(b_bytes)
            conv = convert_file(root / "a.PcbDoc")
        self.assertTrue(any("цикл" in msg for msg in conv.report))
