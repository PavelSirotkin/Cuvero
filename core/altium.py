"""Altium Designer boards (.PcbDoc, binary) converted to Text-IO text for a new board.

The file is a compound file (see cfb.py) with one storage per kind of object. Settings,
components, nets and polygons are property lists ("|KEY=value|..."); tracks, arcs, pads,
vias, texts, fills and regions are binary records. Lengths are in 1/10000 mil with Y up.

The result is Text-IO text (the exchange format of the original program, see textio.py),
which builds the objects, components and their labels with the checked import code. What
cannot be represented exactly is counted in the report.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import count
from math import cos, hypot, radians, sin
from pathlib import Path
from struct import unpack_from

from .cfb import CfbError, CompoundFile
from .foreign import Conversion

UNIT_MM = 2.54e-6  # one Altium unit (1/10000 mil) in mm
NONE16 = 0xFFFF
# Altium layer numbers (V6) -> our layers: C1 1, S1 2, C2 3, S2 4, I1 5, I2 6, O 7.
TOP, BOTTOM, TOP_OVERLAY, BOTTOM_OVERLAY, MULTI_LAYER = 1, 32, 33, 34, 74
KEEPOUT = 56
SIDE_LAYERS = {TOP: 1, BOTTOM: 3, TOP_OVERLAY: 2, BOTTOM_OVERLAY: 4}
MIRROR_LAYERS = {1: 3, 3: 1, 2: 4, 4: 2}
OUTLINE_WIDTH = 0.1  # mm, width of the board contour drawn on layer O
DEFAULT_TEXT_HEIGHT = 1.0
# Capitals of a TrueType text take this part of its height (Arial 1.65 mm: 1.08 mm capitals
# in the Gerber that Altium wrote).
TRUETYPE_CAPS = 0.655


class AltiumError(ValueError):
    pass


def _props(data: bytes) -> list[dict[str, str]]:
    result, pos = [], 0
    while pos + 4 <= len(data):
        length = unpack_from("<I", data, pos)[0] & 0xFFFFFF
        text = data[pos + 4 : pos + 4 + length].rstrip(b"\0").decode("cp1251", "replace")
        pos += 4 + length
        values: dict[str, str] = {}
        for part in text.split("|"):
            if "=" in part:
                key, value = part.split("=", 1)
                values[key.upper()] = value
        result.append(values)
    return result


SUBRECORDS = {2: 6, 5: 2}  # pads and texts have several parts, others one


def _records(data: bytes) -> list[tuple[int, list[bytes]]]:
    result, pos = [], 0
    while pos < len(data):
        kind = data[pos]
        pos += 1
        parts = []
        for _ in range(SUBRECORDS.get(kind, 1)):
            if pos + 4 > len(data):
                raise AltiumError("Обрезанная запись в файле Altium")
            length = unpack_from("<I", data, pos)[0]
            parts.append(data[pos + 4 : pos + 4 + length])
            pos += 4 + length
        result.append((kind, parts))
    return result


def _mil(value: str) -> float:
    """A length property such as "1234.5mil" or "3mm", in mm."""
    value = value.strip().lower()
    if value.endswith("mm"):
        return float(value[:-2])
    if value.endswith("mil"):
        value = value[:-3]
    return float(value) * 0.0254


def _text(data: bytes) -> str:
    if not data:
        return ""
    length = data[0]
    return data[1 : 1 + length].decode("cp1251", "replace")


def _unicode(values: dict[str, str], key: str) -> str:
    """Property text; Altium stores non-ASCII names as UNICODE__KEY=code,code,..."""
    codes = values.get(f"UNICODE__{key}")
    if codes:
        try:
            return "".join(chr(int(c)) for c in codes.split(",") if c)
        except ValueError:
            pass
    return values.get(key, "")


def _name(values: dict[str, str], key: str) -> str:
    """Polygon and similar names stored as character codes "78,79,..." or plain text."""
    value = values.get(key, "")
    if value and all(part.strip().isdigit() for part in value.split(",")):
        return "".join(chr(int(part)) for part in value.split(","))
    return value


class _Frame:
    """Altium units to Text-IO numbers: 1/10000 mm from the top left corner, y down."""

    def __init__(self, left: float, top: float):
        self.left, self.top = left, top

    def x(self, value: float) -> int:
        return round((value * UNIT_MM - self.left) * 10000)

    def y(self, value: float) -> int:
        return round((self.top - value * UNIT_MM) * 10000)

    def pos(self, x: float, y: float) -> str:
        return f"{self.x(x)}/{self.y(y)}"

    def pos_mm(self, x_mm: float, y_mm: float) -> str:
        return f"{_n(x_mm - self.left)}/{_n(self.top - y_mm)}"


@dataclass(frozen=True)
class _Transform:
    """Rigid transform with optional horizontal mirror, in mm with Y up."""

    tx: float = 0.0
    ty: float = 0.0
    angle: float = 0.0  # degrees CCW
    mirror: bool = False  # x -> -x applied before rotation

    @classmethod
    def from_embedded(
        cls,
        ox: float,
        oy: float,
        place_x: float,
        place_y: float,
        dx: float,
        dy: float,
        angle: float,
        mirror: bool,
    ) -> "_Transform":
        sx = (ox - dx) if mirror else (dx - ox)
        sy = dy - oy
        a = radians(angle)
        c, s = cos(a), sin(a)
        tx = place_x + sx * c - sy * s
        ty = place_y + sx * s + sy * c
        return cls(tx=tx, ty=ty, angle=angle % 360, mirror=mirror)

    def compose(self, inner: "_Transform") -> "_Transform":
        tx, ty = self.point(inner.tx, inner.ty)
        mirror = self.mirror ^ inner.mirror
        angle = ((self.angle - inner.angle) if self.mirror else (self.angle + inner.angle)) % 360
        return _Transform(tx=tx, ty=ty, angle=angle, mirror=mirror)

    def point(self, x: float, y: float) -> tuple[float, float]:
        lx = -x if self.mirror else x
        ly = y
        if self.angle:
            a = radians(self.angle)
            c, s = cos(a), sin(a)
            lx, ly = lx * c - ly * s, lx * s + ly * c
        return self.tx + lx, self.ty + ly

    def angle_of(self, deg: float) -> float:
        return ((180.0 - deg if self.mirror else deg) + self.angle) % 360

    def arc(self, sa: float, ea: float) -> tuple[float, float]:
        if (ea - sa) % 360 <= 1e-6:
            return 0.0, 0.0
        if self.mirror:
            return (180.0 - ea + self.angle) % 360, (180.0 - sa + self.angle) % 360
        return (sa + self.angle) % 360, (ea + self.angle) % 360

    def text(self, deg: float, mirrored: bool) -> tuple[float, bool]:
        new_mir = (not mirrored) if self.mirror else mirrored
        new_deg = ((-deg if self.mirror else deg) + self.angle) % 360
        return new_deg, new_mir


@dataclass
class _ParsedBoard:
    board: dict[str, str]
    contour: list[tuple[str, tuple[float, ...]]]
    components: list[dict[str, str]]
    nets: list[str]
    polygons: list[dict[str, str]]
    raw: dict[str, list[tuple[int, list[bytes]]]]
    embedded: list[dict[str, str]]
    used_mid: set[int]


def _n(mm: float) -> int:
    return round(mm * 10000)


def _angle_cw(degrees_ccw: float) -> int:
    """Pad rotation of Text-IO: 1/100 degree clockwise."""
    return round((-degrees_ccw) % 360 * 100) % 36000


def _outline(board: dict[str, str]) -> list[tuple[str, tuple]]:
    """Board contour from Board6: ("line", (x1, y1, x2, y2)) and ("arc", ...) in mm, y up."""
    count = 0
    while f"VX{count}" in board:
        count += 1
    pieces: list[tuple[str, tuple]] = []
    for i in range(count - 1):
        x1, y1 = _mil(board[f"VX{i}"]), _mil(board[f"VY{i}"])
        x2, y2 = _mil(board[f"VX{i + 1}"]), _mil(board[f"VY{i + 1}"])
        if board.get(f"KIND{i}") == "1":
            cx, cy = _mil(board[f"CX{i}"]), _mil(board[f"CY{i}"])
            r = _mil(board[f"R{i}"])
            sa, ea = float(board[f"SA{i}"]), float(board[f"EA{i}"])
            pieces.append(("arc", (cx, cy, r, sa, ea)))
        elif hypot(x2 - x1, y2 - y1) > 1e-6:
            pieces.append(("line", (x1, y1, x2, y2)))
    return pieces


def _keyhole(
    outer: list[tuple[float, float]], holes: list[list[tuple[float, float]]]
) -> list[tuple[float, float]]:
    """One contour with the holes joined to the outline by zero-width cuts."""
    ring = list(outer)
    for hole in sorted(holes, key=lambda h: min(x for x, _ in h)):
        if len(hole) < 3:
            continue
        best = None
        for hi, (hx, hy) in enumerate(hole):
            for ri, (rx, ry) in enumerate(ring):
                d = (hx - rx) ** 2 + (hy - ry) ** 2
                if best is None or d < best[0]:
                    best = (d, hi, ri)
        assert best is not None
        _, hi, ri = best
        turned = hole[hi:] + hole[:hi]
        ring = ring[: ri + 1] + turned + [turned[0], ring[ri]] + ring[ri + 1 :]
    return ring


def _chains(segments: list[tuple[tuple, tuple]]) -> list[list[tuple]]:
    """Join track segments that meet end to end into polylines."""
    ends: dict[tuple, list[int]] = defaultdict(list)
    for i, (a, b) in enumerate(segments):
        ends[a].append(i)
        ends[b].append(i)
    used = [False] * len(segments)
    result = []
    for i in range(len(segments)):
        if used[i]:
            continue
        used[i] = True
        a, b = segments[i]
        line = [a, b]
        for forward in (True, False):
            while True:
                tip = line[-1] if forward else line[0]
                nxt = next((j for j in ends[tip] if not used[j]), None)
                if nxt is None or len(ends[tip]) != 2:
                    break
                used[nxt] = True
                p, q = segments[nxt]
                other = q if p == tip else p
                if forward:
                    line.append(other)
                else:
                    line.insert(0, other)
        result.append(line)
    return result


def _parse_board(data: bytes) -> _ParsedBoard:
    try:
        cfb = CompoundFile(data)
    except CfbError as error:
        raise AltiumError(f"Не файл Altium Designer: {error}") from error
    if not cfb.has("Board6/Data"):
        raise AltiumError("Нет данных платы (Board6): это не двоичный .PcbDoc")

    def stream(path: str) -> bytes:
        return cfb.stream(path) if cfb.has(path) else b""

    board = (_props(stream("Board6/Data")) or [{}])[0]
    components = _props(stream("Components6/Data"))
    nets = [values.get("NAME", "") for values in _props(stream("Nets6/Data"))]
    polygons = _props(stream("Polygons6/Data"))
    embedded = _props(stream("EmbeddedBoards6/Data"))

    used_mid: set[int] = set()
    raw: dict[str, list[tuple[int, list[bytes]]]] = {}
    for key in ("Tracks6", "Arcs6", "Pads6", "Vias6", "Texts6", "Fills6", "Regions6"):
        raw[key] = _records(stream(f"{key}/Data"))
        for kind, parts in raw[key]:
            body = parts[4] if kind == 2 and len(parts) > 4 else parts[0]
            if body and 2 <= body[0] <= 31:
                used_mid.add(body[0])

    return _ParsedBoard(
        board=board,
        contour=_outline(board),
        components=components,
        nets=nets,
        polygons=polygons,
        raw=raw,
        embedded=embedded,
        used_mid=used_mid,
    )


def _board_bounds(
    parsed: _ParsedBoard,
    xf: _Transform | None = None,
) -> tuple[float, float, float, float] | None:
    """(min_x, min_y, max_x, max_y) in mm from contour, falling back to Pads6 + Tracks6."""
    transform = xf or _Transform()
    xs: list[float] = []
    ys: list[float] = []
    for kind, geo in parsed.contour:
        if kind == "line":
            x1, y1 = transform.point(geo[0], geo[1])
            x2, y2 = transform.point(geo[2], geo[3])
            xs += [x1, x2]
            ys += [y1, y2]
        else:
            cx, cy = transform.point(geo[0], geo[1])
            r = geo[2]
            xs += [cx - r, cx + r]
            ys += [cy - r, cy + r]
    if not xs:
        for rec_kind, parts in parsed.raw["Pads6"] + parsed.raw["Tracks6"]:
            body = parts[4] if rec_kind == 2 else parts[0]
            x, y = unpack_from("<2i", body, 13)
            px, py = transform.point(x * UNIT_MM, y * UNIT_MM)
            xs.append(px)
            ys.append(py)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def _collect_placements(
    parsed: _ParsedBoard,
    base_dir: Path | None,
    transform: _Transform,
    seen: frozenset[Path],
    cache: dict[Path, _ParsedBoard],
    report: Counter[str],
    counter: count[int],
    inst_id: int | None,
) -> list[tuple[_ParsedBoard, _Transform, int | None]]:
    placements: list[tuple[_ParsedBoard, _Transform, int | None]] = [(parsed, transform, inst_id)]
    for rec in parsed.embedded:
        if rec.get("ISVIEWPORT", "FALSE").upper() == "TRUE":
            report["встроенные виды (viewport) пропущены"] += 1
            continue
        raw_doc = _unicode(rec, "DOCUMENTPATH").strip()
        if not raw_doc:
            report["встроенная плата без пути пропущена"] += 1
            continue
        doc_path = Path(raw_doc.replace("\\", "/"))
        if doc_path.is_absolute():
            resolved = doc_path.resolve()
        elif base_dir is not None:
            resolved = (base_dir / doc_path).resolve()
        else:
            report[f"не найдена встроенная плата ({doc_path.name})"] += 1
            continue
        if not resolved.is_file():
            report[f"не найдена встроенная плата ({doc_path.name})"] += 1
            continue
        if resolved in seen:
            report["циклические ссылки на встроенные платы пропущены"] += 1
            continue
        child = cache.get(resolved)
        if child is None:
            try:
                child = _parse_board(resolved.read_bytes())
            except (OSError, CfbError, AltiumError):
                report[f"не удалось прочитать встроенную плату ({doc_path.name})"] += 1
                continue
            cache[resolved] = child

        try:
            origin_mode = int(rec.get("ORIGINMODE", "0").strip() or "0")
        except ValueError:
            origin_mode = 0
        if origin_mode == 1:
            bounds = _board_bounds(child)
            ox, oy = (bounds[0], bounds[1]) if bounds is not None else (0.0, 0.0)
        elif origin_mode == 2:
            bounds = _board_bounds(child)
            ox, oy = (
                ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
                if bounds is not None
                else (0.0, 0.0)
            )
        else:
            ox = _mil(child.board.get("ORIGINX", "0"))
            oy = _mil(child.board.get("ORIGINY", "0"))

        place_x = _mil(rec.get("X", "0"))
        place_y = _mil(rec.get("Y", "0"))
        rot = float(rec.get("ROTATION", "0").strip() or "0")
        mirror = rec.get("MIRROR", "FALSE").upper() == "TRUE"
        rows = max(1, int(rec.get("ROWCOUNT", "1").strip() or "1"))
        cols = max(1, int(rec.get("COLCOUNT", "1").strip() or "1"))
        row_sp = _mil(rec.get("ROWSPACING", "0"))
        col_sp = _mil(rec.get("COLSPACING", "0"))

        child_seen = seen | {resolved}
        for r in range(rows):
            for c in range(cols):
                cell = _Transform.from_embedded(
                    ox, oy, place_x, place_y, c * col_sp, r * row_sp, rot, mirror
                )
                composed = transform.compose(cell)
                placements.extend(
                    _collect_placements(
                        child,
                        resolved.parent,
                        composed,
                        child_seen,
                        cache,
                        report,
                        counter,
                        next(counter),
                    )
                )
    return placements


def _emit_board(
    parsed: _ParsedBoard,
    xf: _Transform,
    inst_id: int | None,
    layers: dict[int, int],
    has_two_mid: bool,
    frame: _Frame,
    report: Counter[str],
    lines: list[str],
    line_nets: list[str | None],
) -> None:
    components = parsed.components
    raw = parsed.raw
    mirror_map = dict(MIRROR_LAYERS)
    if has_two_mid:
        mirror_map.update({5: 6, 6: 5})

    def map_layer(ours: int) -> int:
        return mirror_map.get(ours, ours) if xf.mirror else ours

    def net_name(index: int) -> str | None:
        if index >= len(parsed.nets):
            return None
        name = parsed.nets[index]
        if inst_id is not None and name:
            return f"#{inst_id}:{name}"
        return name

    loose: list[tuple[str, str | None]] = []
    by_component: dict[int, list[tuple[str, str | None]]] = defaultdict(list)
    labels: dict[int, dict[str, str]] = defaultdict(dict)

    def put(line: str, component: int, net: str | None = None) -> None:
        if component != NONE16 and component < len(components):
            by_component[component].append((line, net))
        else:
            loose.append((line, net))

    def layer_of(altium: int, what: str) -> int | None:
        ours = layers.get(altium)
        if ours is None:
            report[f"{what} на слоях без соответствия (механические, запретные и т. п.)"] += 1
            return None
        return map_layer(ours)

    # Contour on layer O.
    for kind, geo in parsed.contour:
        if kind == "line":
            x1, y1 = xf.point(geo[0], geo[1])
            x2, y2 = xf.point(geo[2], geo[3])
            loose.append(
                (
                    f"TRACK,LAYER=7,WIDTH={_n(OUTLINE_WIDTH)},P0={frame.pos_mm(x1, y1)},"
                    f"P1={frame.pos_mm(x2, y2)};",
                    None,
                )
            )
        else:
            cx, cy = xf.point(geo[0], geo[1])
            sa, ea = xf.arc(geo[3], geo[4])
            line = _circle_line(7, frame.pos_mm(cx, cy), geo[2], OUTLINE_WIDTH, sa, ea)
            loose.append((line, None))

    # Tracks, joined into polylines where they meet.
    groups: dict[tuple[int, int, int, int], list[tuple[tuple[int, int], tuple[int, int]]]] = (
        defaultdict(list)
    )
    for _, parts in raw["Tracks6"]:
        s = parts[0]
        net, _polygon, component = unpack_from("<3H", s, 3)
        x1, y1, x2, y2, width = unpack_from("<5i", s, 13)
        if s[2] == 2 or s[0] == KEEPOUT:
            report["запретные дорожки (keepout) пропущены"] += 1
            continue
        layer = layer_of(s[0], "дорожки")
        if layer is None:
            continue
        groups[(layer, width, component, net)].append(((x1, y1), (x2, y2)))
    for (layer, width, component, _net), segments in groups.items():
        for chain in _chains(segments):
            points = ",".join(
                f"P{k}={frame.pos_mm(*xf.point(px * UNIT_MM, py * UNIT_MM))}"
                for k, (px, py) in enumerate(chain)
            )
            put(f"TRACK,LAYER={layer},WIDTH={_n(width * UNIT_MM)},{points};", component)

    # Arcs.
    for _, parts in raw["Arcs6"]:
        s = parts[0]
        component = unpack_from("<H", s, 7)[0]
        cx, cy, r = unpack_from("<3i", s, 13)
        sa, ea = unpack_from("<2d", s, 25)
        width = unpack_from("<i", s, 41)[0]
        if s[2] == 2 or s[0] == KEEPOUT:
            report["запретные дуги (keepout) пропущены"] += 1
            continue
        layer = layer_of(s[0], "дуги")
        if layer is None:
            continue
        tcx, tcy = xf.point(cx * UNIT_MM, cy * UNIT_MM)
        nsa, nea = xf.arc(sa, ea)
        put(
            _circle_line(layer, frame.pos_mm(tcx, tcy), r * UNIT_MM, width * UNIT_MM, nsa, nea),
            component,
        )

    # Pads.
    for _, parts in raw["Pads6"]:
        if len(parts) < 5 or len(parts[4]) < 63:
            report["площадки неизвестного вида пропущены"] += 1
            continue
        s, extra = parts[4], parts[5] if len(parts) > 5 else b""
        net, component = unpack_from("<H", s, 3)[0], unpack_from("<H", s, 7)[0]
        x, y, tx, ty = unpack_from("<4i", s, 13)
        hole = unpack_from("<i", s, 45)[0] * UNIT_MM
        shape, direction, plated = s[49], unpack_from("<d", s, 52)[0], s[60]
        w, h = tx * UNIT_MM, ty * UNIT_MM
        pad_net = net_name(net) if net != NONE16 else None
        px, py = xf.point(x * UNIT_MM, y * UNIT_MM)
        pos = frame.pos_mm(px, py)
        new_dir = xf.angle_of(direction)
        if hole > 0:
            if not (tx and ty) and s[102] == 2 and unpack_from("<i", s, 90)[0] > 0:
                report["окна маски вокруг отверстий без меди не переносятся"] += 1
            if len(extra) > 262 and extra[262] == 2:
                report["пазы (продолговатые отверстия) заменены круглыми"] += 1
            bx, by = unpack_from("<2i", s, 37)
            side = 1
            if s[62] != 0 and (tx, ty) != (bx, by):
                if not (tx and ty) and bx and by:
                    side, w, h = 3, bx * UNIT_MM, by * UNIT_MM  # copper on the bottom only
                elif tx and ty and not (bx and by):
                    pass  # copper on the top only
                else:
                    report["площадки с разной медью сверху и снизу взяты по верхней"] += 1
                    side = 0
                if side:
                    report["односторонние площадки (медь только на одной стороне)"] += 1
            else:
                side = 0
            if xf.mirror and side in (1, 3):
                side = mirror_map[side]
            put_lines = _tht_pad(pos, w, h, hole, shape, new_dir, plated, report, side)
            for k, line in enumerate(put_lines):
                put(line, component, pad_net if k == 0 else None)
            continue
        raw_layer = layers.get(s[0]) if s[0] in (TOP, BOTTOM) else None
        if raw_layer is None:
            report["SMD-площадки не на медных слоях пропущены"] += 1
            continue
        layer = map_layer(raw_layer)
        if shape != 2:
            report["круглые и скруглённые SMD-площадки стали прямоугольными"] += 1
        rot = _angle_cw(new_dir)
        line = (
            f"SMDPAD,LAYER={layer},POS={pos},SIZE_X={_n(w)},SIZE_Y={_n(h)}"
            + (f",ROTATION={rot}" if rot else "")
            + ";"
        )
        put(line, component, pad_net)

    # Vias: plated pads.
    for _, parts in raw["Vias6"]:
        s = parts[0]
        net = unpack_from("<H", s, 3)[0]
        x, y, diameter, hole = unpack_from("<4i", s, 13)
        if (s[29], s[30]) not in ((TOP, BOTTOM), (BOTTOM, TOP)):
            report["глухие и скрытые переходы стали сквозными"] += 1
        # Flags 0x20 and 0x40: the via is covered by the solder mask on top and bottom.
        if diameter <= hole:
            report["переходы без медного пояска стали отверстиями без металлизации"] += 1
        tented = s[1] & 0x60 == 0x60
        mask = ",SOLDERMASK=false" if tented else ""
        px, py = xf.point(x * UNIT_MM, y * UNIT_MM)
        loose.append(
            (
                f"PAD,LAYER=1,POS={frame.pos_mm(px, py)},FORM=1,SIZE={_n(diameter * UNIT_MM)},"
                f"DRILL={_n(hole * UNIT_MM)},VIA=true{mask};",
                net_name(net) if net != NONE16 else None,
            )
        )

    # Fills: filled rectangles.
    for _, parts in raw["Fills6"]:
        s = parts[0]
        component = unpack_from("<H", s, 7)[0]
        x1, y1, x2, y2 = unpack_from("<4i", s, 13)
        rotation = unpack_from("<d", s, 29)[0] if len(s) >= 37 else 0.0
        layer = layer_of(s[0], "заливки")
        if layer is None:
            continue
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        hw, hh = abs(x2 - x1) / 2, abs(y2 - y1) / 2
        c, sn = cos(radians(rotation)), sin(radians(rotation))
        corners = [
            xf.point((cx + dx * c - dy * sn) * UNIT_MM, (cy + dx * sn + dy * c) * UNIT_MM)
            for dx, dy in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh))
        ]
        points = ",".join(f"P{k}={frame.pos_mm(*p)}" for k, p in enumerate(corners))
        put(f"ZONE,LAYER={layer},WIDTH=0,{points};", component)

    # Regions: copper areas and poured polygons (holes joined by cuts), board cut-outs.
    for _, parts in raw["Regions6"]:
        s = parts[0]
        component = unpack_from("<H", s, 7)[0]
        holes = unpack_from("<H", s, 14)[0]
        length = unpack_from("<I", s, 18)[0]
        values: dict[str, str] = {}
        for part in s[22 : 22 + length].rstrip(b"\0").decode("cp1251", "replace").split("|"):
            if "=" in part:
                key, value = part.split("=", 1)
                values[key.upper()] = value
        pos = 22 + length
        count_pts = unpack_from("<I", s, pos)[0]
        pos += 4
        outer = [unpack_from("<2d", s, pos + 16 * i) for i in range(count_pts)]
        pos += 16 * count_pts
        cutouts = []
        for _ in range(holes):
            n = unpack_from("<I", s, pos)[0]
            pos += 4
            cutouts.append([unpack_from("<2d", s, pos + 16 * i) for i in range(n)])
            pos += 16 * n
        if values.get("ISBOARDCUTOUT", "").upper() == "TRUE":
            ring = [*outer, outer[0]]
            points = ",".join(
                f"P{k}={frame.pos_mm(*xf.point(px * UNIT_MM, py * UNIT_MM))}"
                for k, (px, py) in enumerate(ring)
            )
            loose.append((f"TRACK,LAYER=7,WIDTH={_n(OUTLINE_WIDTH)},{points};", None))
            continue
        if values.get("KIND", "0") != "0" or s[0] == KEEPOUT or s[2] == 2:
            report["запретные области и вырезы полигонов пропущены"] += 1
            continue
        layer = layer_of(s[0], "области")
        if layer is None or len(outer) < 3:
            continue
        ring = _keyhole(outer, cutouts)
        points = ",".join(
            f"P{k}={frame.pos_mm(*xf.point(px * UNIT_MM, py * UNIT_MM))}"
            for k, (px, py) in enumerate(ring)
        )
        put(f"ZONE,LAYER={layer},WIDTH=0,{points};", component)
    if parsed.polygons:
        report["полигоны перенесены залитыми, как в Altium (без перезаливки)"] += len(
            parsed.polygons
        )

    # Texts.
    for _, parts in raw["Texts6"]:
        s = parts[0]
        component = unpack_from("<H", s, 7)[0]
        x, y, height = unpack_from("<3i", s, 13)
        rotation = unpack_from("<d", s, 27)[0]
        mirrored, stroke = s[35], unpack_from("<i", s, 36)[0]
        is_comment, is_designator = len(s) > 41 and s[40], len(s) > 41 and s[41]
        truetype = len(s) > 43 and s[43] == 1
        text = _text(parts[1]).replace("|", "/")
        raw_layer = layers.get(s[0])
        in_component = component != NONE16 and component < len(components)
        px, py = xf.point(x * UNIT_MM, y * UNIT_MM)
        tpos = frame.pos_mm(px, py)
        new_rot, new_mir = xf.text(rotation, bool(mirrored))
        if in_component and (is_designator or is_comment):
            if raw_layer is None:
                continue
            layer = map_layer(raw_layer)
            key = "ID_TEXT" if is_designator else "VALUE_TEXT"
            if key == "ID_TEXT":
                text = _unicode(components[component], "SOURCEDESIGNATOR") or text
            labels[component][key] = _text_line(
                key,
                layer,
                tpos,
                height * UNIT_MM,
                stroke * UNIT_MM,
                new_rot,
                new_mir,
                text,
                truetype,
            )
            if key == "VALUE_TEXT":
                labels[component]["comment"] = text
            continue
        if raw_layer is None:
            report["тексты на слоях без соответствия"] += 1
            continue
        if text.startswith(".") and in_component:
            report["служебные тексты (.Designator и т. п.) пропущены"] += 1
            continue
        if truetype:
            report["тексты шрифтом TrueType переданы штриховым шрифтом"] += 1
        layer = map_layer(raw_layer)
        put(
            _text_line(
                "TEXT",
                layer,
                tpos,
                height * UNIT_MM,
                stroke * UNIT_MM,
                new_rot,
                new_mir,
                text,
                truetype,
            ),
            component,
        )

    # Text-IO: loose objects, then components with their labels.
    for line, net in loose:
        lines.append(line)
        line_nets.append(net)
    for index, values in enumerate(components):
        members = by_component.get(index, [])
        if not members:
            continue
        is_bottom = values.get("LAYER", "TOP").upper() == "BOTTOM"
        side = 4 if (is_bottom ^ xf.mirror) else 2
        own = labels.get(index, {})
        comment = own.get("comment", "")
        package = _unicode(values, "PATTERN")
        head = "BEGIN_COMPONENT"
        if comment:
            head += f",COMMENT=|{comment}|"
        if package:
            head += f",PACKAGE=|{package}|"
        lines.append(head + ";")
        line_nets.append(None)
        for line, net in members:
            lines.append("   " + line)
            line_nets.append(net)
        cx, cy = xf.point(_mil(values.get("X", "0")), _mil(values.get("Y", "0")))
        designator = _unicode(values, "SOURCEDESIGNATOR")
        comp_pos = frame.pos_mm(cx, cy)
        id_line = own.get("ID_TEXT") or _hidden_label("ID_TEXT", side, comp_pos, designator)
        value_line = own.get("VALUE_TEXT") or _hidden_label("VALUE_TEXT", side, comp_pos, "")
        if values.get("NAMEON", "TRUE").upper() != "TRUE":
            id_line = id_line.replace("ID_TEXT,", "ID_TEXT,VISIBLE=false,", 1)
        if values.get("COMMENTON", "FALSE").upper() != "TRUE":
            value_line = value_line.replace("VALUE_TEXT,", "VALUE_TEXT,VISIBLE=false,", 1)
        for line in (id_line, value_line):
            lines.append("   " + line)
            line_nets.append(None)
        lines.append("END_COMPONENT;")
        line_nets.append(None)


def _convert(
    data: bytes,
    name: str,
    base_dir: Path | None,
    source: Path | None,
) -> Conversion:
    root = _parse_board(data)
    report: Counter[str] = Counter()
    seen = frozenset({source.resolve()}) if source is not None else frozenset()
    cache: dict[Path, _ParsedBoard] = {}
    if source is not None:
        cache[source.resolve()] = root
    placements = _collect_placements(
        root, base_dir, _Transform(), seen, cache, report, count(1), None
    )

    # Mid layers in use across all boards become I1 and I2.
    used_mid: set[int] = set()
    for parsed, _, _ in placements:
        used_mid |= parsed.used_mid
    mid = sorted(used_mid)
    layers = dict(SIDE_LAYERS)
    for altium_layer, ours in zip(mid, (5, 6), strict=False):
        layers[altium_layer] = ours
    if len(mid) > 2:
        report[f"внутренние слои сверх двух ({len(mid) - 2}) пропущены"] += 1
    has_two_mid = len(mid) >= 2

    # Combined board frame: contours across all placements, else pads/tracks.
    contour_boxes = []
    for parsed, xf, _ in placements:
        if parsed.contour:
            box = _board_bounds(parsed, xf)
            if box is not None:
                contour_boxes.append(box)
    boxes = contour_boxes or [
        box
        for parsed, xf, _ in placements
        if (box := _board_bounds(parsed, xf)) is not None
    ]
    if not boxes:
        raise AltiumError("На плате нет объектов")
    margin = 2.0
    left = min(b[0] for b in boxes) - margin
    bottom = min(b[1] for b in boxes) - margin
    right = max(b[2] for b in boxes) + margin
    top = max(b[3] for b in boxes) + margin
    frame = _Frame(left, top)

    lines: list[str] = []
    line_nets: list[str | None] = []
    for parsed, xf, inst_id in placements:
        _emit_board(parsed, xf, inst_id, layers, has_two_mid, frame, report, lines, line_nets)

    # Only object lines produce objects; keep nets for them alone.
    object_nets = [
        net
        for line, net in zip(lines, line_nets, strict=True)
        if not line.strip().startswith(("BEGIN_COMPONENT", "END_COMPONENT"))
    ]
    return Conversion(
        name=name,
        width=round(right - left, 4),
        height=round(top - bottom, 4),
        text="\r\n".join(lines) + "\r\n",
        multilayer=bool(mid),
        nets=object_nets,
        report=+report,
    )


def convert(
    data: bytes,
    name: str = "Altium",
    *,
    base_dir: Path | None = None,
) -> Conversion:
    return _convert(data, name, base_dir=base_dir, source=None)


def _circle_line(layer: int, centre: str, radius: float, width: float, sa: float, ea: float) -> str:
    line = f"CIRCLE,LAYER={layer},CENTER={centre},RADIUS={_n(radius)},WIDTH={_n(width)}"
    if (ea - sa) % 360 > 1e-6:
        line += f",START={round((sa % 360) * 1000)},STOP={round((ea % 360) * 1000)}"
    return line + ";"


def _tht_pad(
    pos: str,
    w: float,
    h: float,
    hole: float,
    shape: int,
    direction: float,
    plated: int,
    report: Counter,
    side: int = 0,
) -> list[str]:
    """A through-hole pad; long pads of another proportion than 2:1 get copper tracks.

    side 0: copper on both sides; 1 or 3: copper on that side only (an unplated pad).
    """
    via = ",VIA=true" if plated and not side else ""
    pad_layer = side or 1
    if w <= 0 or h <= 0:
        return [f"PAD,LAYER={pad_layer},POS={pos},FORM=1,SIZE={_n(hole)},DRILL={_n(hole)};"]
    angle = direction
    if h > w:
        w, h, angle = h, w, direction + 90
    ratio = w / h
    rotation = _angle_cw(angle)
    rot = f",ROTATION={rotation}" if rotation else ""
    if ratio < 1.05 and not plated and not side and w > hole:
        # An unplated hole with copper on both sides: our unplated pads have copper on
        # their own side only, so the other side gets a copper ring of the same size.
        report["неметаллизированные отверстия с медью с двух сторон: кольцо на C2"] += 1
        form = {1: 1, 2: 3, 3: 2}.get(shape, 1)
        x, y = (int(v) for v in pos.split("/"))
        return [
            f"PAD,LAYER=1,POS={pos},FORM={form},SIZE={_n(w)},DRILL={_n(hole)}{rot};",
            f"CIRCLE,LAYER=3,SOLDERMASK=true,CENTER={pos},RADIUS={_n((w + hole) / 4)},"
            f"WIDTH={_n((w - hole) / 2)};",
        ]
    if ratio < 1.05:
        form = {1: 1, 2: 3, 3: 2}.get(shape, 1)
        return [
            f"PAD,LAYER={pad_layer},POS={pos},FORM={form},SIZE={_n(w)},DRILL={_n(hole)}{via}{rot};"
        ]
    if abs(ratio - 2) < 0.2:
        form = {1: 4, 2: 6, 3: 5}.get(shape, 4)
        return [
            f"PAD,LAYER={pad_layer},POS={pos},FORM={form},SIZE={_n(h)},DRILL={_n(hole)}{via}{rot};"
        ]
    # Another proportion: a round (or square) pad of the small size, and the long copper
    # as a track of the pad's width on both sides, with an opening in the solder mask.
    report["продолговатые площадки дополнены дорожками (пропорция не 2:1)"] += 1
    form = 3 if shape == 2 else 1
    lines = [
        f"PAD,LAYER={pad_layer},POS={pos},FORM={form},SIZE={_n(h)},DRILL={_n(hole)}{via}{rot};"
    ]
    x, y = (int(v) for v in pos.split("/"))
    half = (w - h) / 2 * 10000
    a = radians(angle)
    dx, dy = round(half * cos(a)), round(-half * sin(a))  # Text-IO y points down
    for layer in (side,) if side else (1, 3):
        lines.append(
            f"TRACK,LAYER={layer},SOLDERMASK=true,WIDTH={_n(h)},"
            f"P0={x - dx}/{y - dy},P1={x + dx}/{y + dy};"
        )
    return lines


def _text_line(
    kind: str,
    layer: int,
    pos: str,
    height: float,
    stroke: float,
    rotation: float,
    mirrored: bool,
    text: str,
    truetype: bool = False,
) -> str:
    """A text with letters of the same size as Altium's on the board.

    Altium's stroke text height runs between the stroke centres, so its letters stand
    height + stroke tall; ours stand exactly the text height tall (with their stroke). A
    TrueType height is the font's whole line: its capitals take TRUETYPE_CAPS of it.
    """
    height = height or DEFAULT_TEXT_HEIGHT
    spacing = 1
    if truetype:
        height *= TRUETYPE_CAPS
        weight = 1
        spacing = 2  # TrueType letters are wider than ours: wide spacing comes closest
    else:
        ratio = stroke / height if height else 0.11
        weight = 0 if ratio < 0.085 else (1 if ratio < 0.135 else 2)
        # Our letters with their strokes stand about 5 % above the text height.
        height = (height + stroke) / 1.05
    line = f"{kind},LAYER={layer},POS={pos},HEIGHT={_n(height)}"
    if weight != 1:
        line += f",THICKNESS={weight}"
    if spacing != 1:
        line += f",STYLE={spacing}"
    if mirrored:
        line += ",MIRROR_HORZ=true"
    turn = round(((-rotation) % 360) * 1000) % 360000
    if turn:
        line += f",ROTATION={turn}"
    return line + f",TEXT=|{text}|;"


def _hidden_label(kind: str, layer: int, pos: str, text: str) -> str:
    return f"{kind},VISIBLE=false,LAYER={layer},POS={pos},HEIGHT={_n(1.0)},TEXT=|{text}|;"


def convert_file(path: Path) -> Conversion:
    return _convert(path.read_bytes(), path.stem, base_dir=path.parent, source=path)
