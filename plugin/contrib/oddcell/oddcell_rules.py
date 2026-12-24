"""Finds formulas that look wrong because of the cells around them. Knows nothing about LibreOffice."""
import re
from collections import namedtuple

# row and column count from 0
Finding = namedtuple("Finding", "row column kind title detail")

REFERENCE = re.compile(
    r"""("(?:[^"]|"")*")            # a text
      | ('(?:[^']|'')*'|[A-Za-z_][\w.]*(?=\s*\()|[A-Za-z_]\w*(?=\.))   # a sheet, or a function
      | (?<!\w)(\$?)([A-Za-z]{1,3})(\$?)([0-9]+)(?![\w(.])""", re.X)
SUM = re.compile(r"^=(SUM|AVERAGE|MIN|MAX|COUNT)\(\$?([A-Z]{1,3})\$?([0-9]+):\$?([A-Z]{1,3})\$?([0-9]+)\)$", re.I)
# A total of its own column, or of its own row, as relative() writes it
OWN_COLUMN = re.compile(r"^=\w+\(R[^;:]*C\[0\]:R[^;:]*C\[0\]\)$")
OWN_ROW = re.compile(r"^=\w+\(R\[0\]C[^;:]*:R\[0\]C[^;:]*\)$")
NUMBER = re.compile(r"^[\s\u00a0]*[-+]?(\d{1,3}([.,\u00a0 ]\d{3})+|\d+)([.,]\d+)?[\s\u00a0]*%?[\s\u00a0]*$")


def column_number(letters):
    n = 0
    for c in letters.upper():
        n = n * 26 + ord(c) - 64
    return n - 1


def column_name(n):
    name = ""
    n += 1
    while n:
        n, rest = divmod(n - 1, 26)
        name = chr(65 + rest) + name
    return name


def address(row, column):
    return column_name(column) + str(row + 1)


def relative(formula, row, column):
    """The formula as seen from its cell: =A1*2 in B1 and =A2*2 in B2 become the same."""
    def replace(m):
        if m.group(1) or m.group(2):
            return m.group(0)
        c, r = column_number(m.group(4)), int(m.group(6)) - 1
        return "R%sC%s" % (r if m.group(5) else "[%d]" % (r - row), c if m.group(3) else "[%d]" % (c - column))
    return REFERENCE.sub(replace, formula)


def is_formula(text):
    return isinstance(text, str) and text.startswith("=")


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check(formulas, values, first_row=0, first_column=0, errors=()):
    """
    formulas, values: rows of cells. An empty cell is "", a number is a float, a formula starts with "=".
    errors: {(row, column): "#REF!"} counted like the sheet
    """
    found = {}

    def add(r, c, kind, title, detail):
        found.setdefault((r, c), Finding(r, c, kind, title, detail))

    height = len(values)
    width = len(values[0]) if height else 0

    def at(r, c):
        """What stands in a cell: (kind, relative formula)"""
        f, v = formulas[r][c], values[r][c]
        if is_formula(f):
            return "formula", relative(f, r + first_row, c + first_column)
        if is_number(v):
            return "number", None
        return ("text" if v not in ("", None) else "empty"), None

    cells = [[at(r, c) for c in range(width)] for r in range(height)]

    for (r, c), what in dict(errors).items():
        # Only where the error begins: the others follow from it
        i, j = r - first_row, c - first_column
        f = formulas[i][j]
        origins = [(int(m.group(6)) - 1, column_number(m.group(4))) for m in REFERENCE.finditer(f)
                   if m.group(4) and f[m.start() - 1] != "."]
        if not any(o in errors for o in origins):
            add(r, c, "error", what, "The formula %s has no result." % f)

    # A formula that differs from its neighbours, along columns and along rows
    for down in (True, False):
        outer, inner = (width, height) if down else (height, width)
        for a in range(outer):
            line = [cells[b][a] if down else cells[a][b] for b in range(inner)]
            for b in range(inner):
                kind, own = line[b]
                if kind not in ("formula", "number"):
                    continue
                before = same_run(line, b - 1, -1)
                after = same_run(line, b + 1, 1)
                if not before or not after or before[0] != after[0] or before[0] == own:
                    continue
                if before[1] + after[1] < 4:
                    continue
                r, c = (b, a) if down else (a, b)
                if kind == "formula" and (OWN_COLUMN if down else OWN_ROW).match(own):
                    continue  # a subtotal
                beside = [cells[i][j] for i, j in (((r, c - 1), (r, c + 1)) if down else ((r - 1, c), (r + 1, c)))
                          if 0 <= i < height and 0 <= j < width]
                if beside.count(cells[r][c]) >= (1 if kind == "formula" else 3 if down else 2):
                    continue  # the same as its neighbours in the other direction: a row or column of its own
                where = ("above and below", "column") if down else ("left and right", "row")
                neighbour = formulas[r - 1][c] if down else formulas[r][c - 1]
                spot = (r + first_row, c + first_column)
                if kind == "number":
                    add(spot[0], spot[1], "typed", "A number between formulas",
                        "The cells %s are calculated (%s), but here someone typed %s. It will not change with the rest."
                        % (where[0], neighbour, show(values[r][c])))
                else:
                    add(spot[0], spot[1], "different", "A different formula",
                        "Here is %s. The cells %s follow another pattern: %s." % (formulas[r][c], where[0], neighbour))

    for r in range(height):
        for c in range(width):
            row, column = r + first_row, c + first_column
            f, v = formulas[r][c], values[r][c]
            if cells[r][c][0] == "formula":
                missed = missed_by_sum(f, row, column, cells, first_row, first_column)
                if missed:
                    add(row, column, "range", "%s leaves out %s" % (SUM.match(f).group(1).upper(), missed),
                        "%s stops just before %s, which has a number too." % (f, missed))
            elif cells[r][c][0] == "text" and NUMBER.match(str(v)):
                near = [cells[i][c][0] for i in range(max(0, r - 5), min(height, r + 6)) if i != r]
                if sum(k in ("number", "formula") for k in near) >= 2:
                    add(row, column, "text", "A number that is text",
                        "\u201c%s\u201d looks like a number, but it is text. SUM and most other functions ignore it." % v)
    return sorted(found.values(), key=lambda x: (x.column, x.row))


def same_run(line, b, step):
    """How many cells in a row have the same formula, up to four: (formula, how many)"""
    if not 0 <= b < len(line) or line[b][0] != "formula":
        return None
    n = 0
    first = line[b][1]
    while n < 4 and 0 <= b < len(line) and line[b] == ("formula", first):
        n += 1
        b += step
    return first, n


def missed_by_sum(formula, row, column, cells, first_row, first_column):
    m = SUM.match(formula)
    if not m:
        return None
    left, right = sorted((column_number(m.group(2)), column_number(m.group(4))))
    top, bottom = sorted((int(m.group(3)) - 1, int(m.group(5)) - 1))

    def numeric(r, c):
        i, j = r - first_row, c - first_column
        if not (0 <= i < len(cells) and 0 <= j < len(cells[0])):
            return False
        kind, own = cells[i][j]
        # Another total is not something that was forgotten
        return kind == "number" or kind == "formula" and not (OWN_COLUMN if left == right else OWN_ROW).match(own)

    if left == right == column and bottom < row and top < bottom:
        # The total below a column. Everything between the range and the total has to be numbers.
        gap = range(bottom + 1, row)
        if gap and all(numeric(r, column) for r in gap) and all(numeric(r, column) for r in (bottom, top)):
            return names(gap, column, True)
    if top == bottom == row and right < column and left < right:
        gap = range(right + 1, column)
        if gap and all(numeric(row, c) for c in gap) and all(numeric(row, c) for c in (left, right)):
            return names(gap, row, False)
    return None


def names(gap, other, down):
    first, last = [address(i, other) if down else address(other, i) for i in (gap[0], gap[-1])]
    return first if first == last else "%s to %s" % (first, last)


def show(number):
    return "%d" % number if number == int(number) else "%s" % number
