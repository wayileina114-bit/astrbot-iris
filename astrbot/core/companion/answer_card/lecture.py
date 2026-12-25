"""Markdown layout and bounded function plots for local lecture cards."""

import ast
import itertools
import json
import math
from fractions import Fraction
from html import escape

LECTURE_PROMPT = """
聊天照常。完整推导/多解/图解/明确渲图时，公开 reply 写讲义，delivery="text"，保留外层 JSON。渲染勿用生图/Python/Shell。~~~~lecture 开、~~~~ 闭，均独占行。Markdown 首行 # 标题，接题目及 > 最终结果，按需 ##（分析/步骤/检验）。可用 **重点**、有序列表、表格（分类/对比/符号表）。行内 $...$，独占行 $$；推导分行，留条件/上下限/单位。
涉及函数图像的题（定义域/值域/单调/极值/零点/交点/面积/不等式/方程根等），推导后附 ```answer-plot（内仅 JSON），由系统绘图，勿手算点：{"title":"","x_range":[-4,4],"y_range":[-3,3],"series":[{"label":"f(x)","expr":"x^3-3*x"}],"marks":[{"x":-1,"label":"极大值 (-1, 2)"}],"vlines":[{"x":0,"label":"x=0"}],"hlines":[{"y":1,"label":"y=1"}]}。expr 用 x、+-*/^、括号及 sin cos tan asin acos atan exp ln log(x,底) sqrt abs pi e；也可用 "points":[[0,0],[1,1]]（2–120 点，x 升序）。1–4 条曲线，fill:true 填至 y=0，dashed:true 虚线。marks≤12，标零点/极值/交点/拐点；渐近线用 vlines/hlines；x_range 须覆盖关键点，y_range 可省略。图后用一两句读图。正文完整，勿解释格式。
""".strip()

_PLOT_IDS = itertools.count(1)
_COLORS = ("#4a37d3", "#0c9a8f", "#e8590c", "#c2255c")
_MAX_EXPR_NODES = 120
_SAMPLES = 480
_WIDTH, _HEIGHT = 720, 400
_LEFT, _RIGHT, _TOP, _BOTTOM = 66, 692, 34, 342

_CONSTANTS = {"pi": math.pi, "e": math.e, "tau": math.tau}


def _cbrt(value):
    return math.copysign(abs(value) ** (1 / 3), value)


def _sign(value):
    return (value > 0) - (value < 0)


_FUNCTIONS = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "sec": lambda v: 1 / math.cos(v),
    "csc": lambda v: 1 / math.sin(v),
    "cot": lambda v: 1 / math.tan(v),
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "arcsin": math.asin,
    "arccos": math.acos,
    "arctan": math.atan,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "exp": math.exp,
    "ln": math.log,
    "log": math.log,
    "log2": math.log2,
    "log10": math.log10,
    "sqrt": math.sqrt,
    "cbrt": _cbrt,
    "abs": abs,
    "floor": math.floor,
    "ceil": math.ceil,
    "sign": _sign,
    "min": min,
    "max": max,
}

_BINARY_OPERATORS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.FloorDiv)


def _safe_pow(base, exponent):
    """Real-valued power with bounded exponents and odd-root support."""
    base = float(base)
    exponent = float(exponent)
    if not (math.isfinite(base) and math.isfinite(exponent)):
        raise ValueError
    if abs(exponent) > 64 or abs(base) > 1e12:
        raise OverflowError
    if base < 0 and exponent != int(exponent):
        ratio = Fraction(exponent).limit_denominator(20)
        if ratio.denominator % 2 == 0 or abs(float(ratio) - exponent) > 1e-9:
            raise ValueError
        result = abs(base) ** exponent
        return -result if ratio.numerator % 2 else result
    return base**exponent


def _compile_expression(source):
    """Validate an expression and return a callable of x, or None."""
    if not isinstance(source, str) or not source.strip() or len(source) > 200:
        return None
    text = (
        source.strip()
        .replace("^", "**")
        .replace("×", "*")
        .replace("÷", "/")
        .replace("−", "-")
    )
    if text.lower().startswith(("y=", "f(x)=")):
        text = text.split("=", 1)[1]
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    count = 0
    call_targets = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    for node in ast.walk(tree):
        count += 1
        if count > _MAX_EXPR_NODES:
            return None
        if isinstance(node, ast.Expression | ast.Load | ast.UnaryOp | ast.UAdd | ast.USub):
            continue
        if isinstance(node, ast.BinOp | ast.operator):
            if isinstance(node, ast.BinOp) and not isinstance(node.op, _BINARY_OPERATORS):
                return None
            continue
        if isinstance(node, ast.Constant):
            if type(node.value) not in (int, float):
                return None
            continue
        if isinstance(node, ast.Name):
            if id(node) in call_targets:
                continue
            if node.id != "x" and node.id not in _CONSTANTS:
                return None
            continue
        if isinstance(node, ast.Call):
            if (
                not isinstance(node.func, ast.Name)
                or node.func.id not in _FUNCTIONS
                or node.keywords
                or not 1 <= len(node.args) <= 2
            ):
                return None
            continue
        return None

    def evaluate(node, x):
        if isinstance(node, ast.Expression):
            return evaluate(node.body, x)
        if isinstance(node, ast.Constant):
            return float(node.value)
        if isinstance(node, ast.Name):
            return x if node.id == "x" else _CONSTANTS[node.id]
        if isinstance(node, ast.UnaryOp):
            value = evaluate(node.operand, x)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp):
            left, right = evaluate(node.left, x), evaluate(node.right, x)
            op = node.op
            if isinstance(op, ast.Add):
                return left + right
            if isinstance(op, ast.Sub):
                return left - right
            if isinstance(op, ast.Mult):
                return left * right
            if isinstance(op, ast.Div):
                return left / right
            if isinstance(op, ast.Pow):
                return _safe_pow(left, right)
            if isinstance(op, ast.Mod):
                return left % right
            return left // right
        func = _FUNCTIONS[node.func.id]
        return func(*(evaluate(arg, x) for arg in node.args))

    def call(x):
        try:
            value = evaluate(tree, x)
        except (ValueError, ZeroDivisionError, OverflowError, TypeError, RecursionError):
            return None
        if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 1e12:
            return None
        return float(value)

    return call


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and -1e12 <= value <= 1e12


def _format_tick(value):
    text = f"{value:.6g}"
    if text in ("-0", "0"):
        return "0"
    return text.replace("-", "\u2212")


def _nice_ticks(low, high, target=6):
    span = high - low
    if not span > 0:
        return []
    raw = span / target
    magnitude = 10 ** math.floor(math.log10(raw))
    step = magnitude * 10
    for multiplier in (1, 2, 2.5, 5, 10):
        if multiplier * magnitude >= raw:
            step = multiplier * magnitude
            break
    first, last = math.ceil(low / step - 1e-9), math.floor(high / step + 1e-9)
    return [index * step for index in range(first, last + 1)][:16]


def _text_width(text, size=13):
    return sum(size if ord(char) > 255 else size * 0.56 for char in text)


def _y_view(values, explicit):
    if (
        isinstance(explicit, list)
        and len(explicit) == 2
        and all(_number(v) for v in explicit)
        and explicit[0] < explicit[1]
    ):
        return float(explicit[0]), float(explicit[1])
    ordered = sorted(values)
    low, high = ordered[0], ordered[-1]
    if len(ordered) >= 20:
        q_low = ordered[int(len(ordered) * 0.03)]
        q_high = ordered[min(len(ordered) - 1, int(len(ordered) * 0.97))]
        if q_high > q_low and (high - low) > 6 * (q_high - q_low):
            low, high = q_low, q_high
    if high == low:
        low, high = low - 1, high + 1
    span = high - low
    if 0 < low < 0.6 * span:
        low = 0.0
    elif -0.6 * span < high < 0:
        high = 0.0
    span = high - low
    return low - span * 0.07, high + span * 0.07


def plot_html(source: str) -> str:
    """Draw an SVG from validated, bounded plot data.

    Args:
        source: An answer-plot JSON block. Curves may use a safe ``expr`` of x
            sampled locally or explicit ``points``.

    Returns:
        A styled chart figure, or a short notice if the data cannot be plotted.
    """
    unavailable = '<p class="plot-unavailable">图表数据不足，请参照上方推导。</p>'
    if len(source) > 24_000:
        return unavailable
    try:
        spec = json.loads(source)
        series = spec["series"]
        if not isinstance(series, list) or not 1 <= len(series) <= 4:
            return unavailable
        x_range = spec.get("x_range")
        has_range = (
            isinstance(x_range, list)
            and len(x_range) == 2
            and all(_number(v) for v in x_range)
            and 0 < x_range[1] - x_range[0] <= 1e6
        )
        lo_x, hi_x = (float(x_range[0]), float(x_range[1])) if has_range else (-5.0, 5.0)
        curves = []
        for line in series:
            if not isinstance(line, dict):
                return unavailable
            if "expr" in line:
                function = _compile_expression(line["expr"])
                if function is None:
                    return unavailable
                start, end = lo_x, hi_x
                own = line.get("x_range")
                if (
                    isinstance(own, list)
                    and len(own) == 2
                    and all(_number(v) for v in own)
                    and 0 < own[1] - own[0] <= 1e6
                ):
                    start, end = float(own[0]), float(own[1])
                step = (end - start) / _SAMPLES
                curves.append(
                    (
                        [
                            (start + step * i, function(start + step * i))
                            for i in range(_SAMPLES + 1)
                        ],
                        function,
                    )
                )
                continue
            pairs = line["points"]
            if not isinstance(pairs, list) or not 2 <= len(pairs) <= 120:
                return unavailable
            coordinates = []
            for x, y in pairs:
                if not (_number(x) and _number(y)):
                    return unavailable
                if coordinates and x < coordinates[-1][0]:
                    return unavailable
                coordinates.append((float(x), float(y)))
            curves.append((coordinates, None))
    except (ValueError, TypeError, KeyError, RecursionError, AttributeError):
        return unavailable

    primary = next((fn for _, fn in curves if fn is not None), None)
    marks = []
    for item in spec.get("marks", [])[:12] if isinstance(spec.get("marks"), list) else []:
        if not isinstance(item, dict) or not _number(item.get("x")):
            continue
        mark_y = item.get("y")
        if not _number(mark_y):
            mark_y = primary(item["x"]) if primary else None
        if mark_y is None:
            continue
        marks.append((float(item["x"]), float(mark_y), item.get("label")))
    vlines = [
        (float(i["x"]), i.get("label"))
        for i in (spec.get("vlines") if isinstance(spec.get("vlines"), list) else [])[:6]
        if isinstance(i, dict) and _number(i.get("x"))
    ]
    hlines = [
        (float(i["y"]), i.get("label"))
        for i in (spec.get("hlines") if isinstance(spec.get("hlines"), list) else [])[:6]
        if isinstance(i, dict) and _number(i.get("y"))
    ]

    finite = [(x, y) for coords, _ in curves for x, y in coords if y is not None]
    if not finite:
        return unavailable
    if has_range:
        x_min, x_max = lo_x, hi_x
    else:
        x_min, x_max = min(x for x, _ in finite), max(x for x, _ in finite)
    if x_min == x_max:
        x_min, x_max = x_min - 1, x_max + 1
    y_values = [y for _, y in finite] + [m[1] for m in marks] + [h[0] for h in hlines]
    y_min, y_max = _y_view(y_values, spec.get("y_range"))
    if not all(math.isfinite(v) for v in (y_min, y_max)) or y_max - y_min <= 0:
        return unavailable

    plot_w, plot_h = _RIGHT - _LEFT, _BOTTOM - _TOP

    def px(value):
        return _LEFT + plot_w * (value - x_min) / (x_max - x_min)

    def py(value):
        return _BOTTOM - plot_h * (value - y_min) / (y_max - y_min)

    def label_text(value, limit=40):
        return escape(value[:limit]) if isinstance(value, str) else ""

    uid = next(_PLOT_IDS)
    svg = [
        f'<svg viewBox="0 0 {_WIDTH} {_HEIGHT}" role="img" aria-label="函数图像" '
        'xmlns="http://www.w3.org/2000/svg">',
        f'<defs><clipPath id="pc{uid}"><rect x="{_LEFT}" y="{_TOP}" width="{plot_w}" '
        f'height="{plot_h}"/></clipPath>'
        f'<linearGradient id="pb{uid}" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0" stop-color="#ffffff"/><stop offset="1" stop-color="#f6f5ff"/>'
        "</linearGradient></defs>",
        f'<rect x="{_LEFT}" y="{_TOP}" width="{plot_w}" height="{plot_h}" rx="8" '
        f'fill="url(#pb{uid})" stroke="#e1def8"/>',
    ]
    for tick in _nice_ticks(x_min, x_max):
        x = px(tick)
        svg.append(
            f'<path d="M{x:.1f} {_TOP}V{_BOTTOM}" stroke="#e7e5f7" stroke-dasharray="4 4"/>'
            f'<text x="{x:.1f}" y="{_BOTTOM + 20}" text-anchor="middle">{_format_tick(tick)}</text>'
        )
    for tick in _nice_ticks(y_min, y_max):
        y = py(tick)
        svg.append(
            f'<path d="M{_LEFT} {y:.1f}H{_RIGHT}" stroke="#e7e5f7" stroke-dasharray="4 4"/>'
            f'<text x="{_LEFT - 9}" y="{y + 4.5:.1f}" text-anchor="end">{_format_tick(tick)}</text>'
        )
    svg.append(f'<g clip-path="url(#pc{uid})">')
    if x_min < 0 < x_max:
        svg.append(f'<path d="M{px(0):.1f} {_TOP}V{_BOTTOM}" stroke="#4b5675" stroke-width="1.6"/>')
    if y_min < 0 < y_max:
        svg.append(f'<path d="M{_LEFT} {py(0):.1f}H{_RIGHT}" stroke="#4b5675" stroke-width="1.6"/>')
    baseline = min(max(py(0), _TOP), _BOTTOM)
    span_y = y_max - y_min

    for x_value, _label in vlines:
        if x_min <= x_value <= x_max:
            svg.append(
                f'<path d="M{px(x_value):.1f} {_TOP}V{_BOTTOM}" stroke="#e03131" '
                'stroke-width="1.6" stroke-dasharray="7 5" opacity=".8"/>'
            )
    for y_value, _label in hlines:
        if y_min <= y_value <= y_max:
            svg.append(
                f'<path d="M{_LEFT} {py(y_value):.1f}H{_RIGHT}" stroke="#e03131" '
                'stroke-width="1.6" stroke-dasharray="7 5" opacity=".8"/>'
            )

    legends = []
    for index, ((coords, _fn), line) in enumerate(zip(curves, series, strict=True)):
        color = _COLORS[index]
        segments, current = [], []
        previous = None
        for x, y in coords:
            if y is None:
                if current:
                    segments.append(current)
                current, previous = [], None
                continue
            if (
                previous is not None
                and previous * y < 0
                and abs(y - previous) > 0.6 * span_y
                and len(coords) > 120
            ):
                segments.append(current)
                current = []
            current.append((x, y))
            previous = y
        if current:
            segments.append(current)
        dash = ' stroke-dasharray="9 6"' if line.get("dashed") is True else ""
        for segment in segments:
            vertices = " ".join(f"{px(x):.1f},{py(y):.1f}" for x, y in segment)
            if line.get("fill") is True and len(segment) > 1:
                svg.append(
                    f'<polygon points="{px(segment[0][0]):.1f},{baseline:.1f} {vertices} '
                    f'{px(segment[-1][0]):.1f},{baseline:.1f}" fill="{color}" fill-opacity=".13"/>'
                )
            svg.append(
                f'<polyline points="{vertices}" fill="none" stroke="{color}" stroke-width="3.4" '
                f'stroke-linejoin="round" stroke-linecap="round"{dash}/>'
            )
        name = label_text(line.get("label"), 60) if isinstance(line, dict) else ""
        if name or len(series) > 1:
            legends.append(
                f'<span class="lg"><i style="background:{color}"></i>{name or index + 1}</span>'
            )
    svg.append("</g>")

    notes = []
    placed = []

    def put_label(cx, cy, text, color, *, vertical=False, horizontal=False):
        width = _text_width(text) + 4
        if horizontal:
            candidates = [(_RIGHT - 8, cy - 7, "end"), (_RIGHT - 8, cy + 19, "end")]
        elif vertical:
            candidates = [(cx + 6, _TOP + 18, "start"), (cx + 6, _TOP + 38, "start")]
            if cx + 6 + width > _RIGHT:
                candidates = [(cx - 6, _TOP + 18, "end"), (cx - 6, _TOP + 38, "end")]
        else:
            anchor = "middle"
            if cx + width / 2 > _RIGHT - 4:
                anchor = "end"
            elif cx - width / 2 < _LEFT + 4:
                anchor = "start"
            candidates = [
                (cx, cy - 14, anchor),
                (cx, cy + 26, anchor),
                (cx, cy - 36, anchor),
                (cx, cy + 48, anchor),
            ]
        for tx, ty, anchor in candidates:
            if anchor == "middle":
                box = (tx - width / 2, ty - 14, tx + width / 2, ty + 4)
            elif anchor == "start":
                box = (tx, ty - 14, tx + width, ty + 4)
            else:
                box = (tx - width, ty - 14, tx, ty + 4)
            if (
                box[1] < _TOP - 2
                or box[3] > _BOTTOM + 2
                or any(
                    box[0] < o[2] and box[2] > o[0] and box[1] < o[3] and box[3] > o[1]
                    for o in placed
                )
            ):
                continue
            placed.append(box)
            notes.append(
                f'<text class="halo" x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anchor}" '
                f'fill="{color}" font-weight="600">{text}</text>'
            )
            return

    for x_value, text in vlines:
        if x_min <= x_value <= x_max and isinstance(text, str) and text:
            put_label(px(x_value), _TOP, escape(text[:30]), "#c92a2a", vertical=True)
    for y_value, text in hlines:
        if y_min <= y_value <= y_max and isinstance(text, str) and text:
            put_label(_RIGHT, py(y_value), escape(text[:30]), "#c92a2a", horizontal=True)
    for x_value, y_value, text in marks:
        if not (x_min <= x_value <= x_max and y_min <= y_value <= y_max):
            continue
        cx, cy = px(x_value), py(y_value)
        notes.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="6" fill="#fff" stroke="#1b2236" '
            'stroke-width="2.6"/>'
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="2.2" fill="#1b2236"/>'
        )
        if isinstance(text, str) and text:
            put_label(cx, cy, escape(text[:40]), "#1b2236")
    svg.extend(notes)

    x_label = label_text(spec.get("x_label", "x"), 20) or "x"
    y_label = label_text(spec.get("y_label", "y"), 20) or "y"
    svg.append(
        f'<text class="axis" x="{_RIGHT}" y="{_HEIGHT - 12}" text-anchor="end">{x_label}</text>'
        f'<text class="axis" x="{_LEFT}" y="22">{y_label}</text></svg>'
    )
    title = label_text(spec.get("title"), 80)
    caption = f"<figcaption>{title}</figcaption>" if title else ""
    legend = f'<div class="legend">{"".join(legends)}</div>' if legends else ""
    return f'<figure class="lecture-plot">{caption}{"".join(svg)}{legend}</figure>'
