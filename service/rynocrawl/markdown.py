"""An element tree as Markdown, for the parts of HTML that markdownify writes wrongly:
code blocks whose lines are elements, tables that hold blocks, and sub- and superscripts.
"""

import collections
import re
from typing import Any

from bs4 import Comment, Tag
from markdownify import MarkdownConverter

from .injection import BLOCK_TAGS

HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")


# The elements that start a line of a code block. The cells of a row share one.
LINE_TAGS = BLOCK_TAGS - {"td", "th", "br"}


# A mark on code_text()'s stack where a line starts or ends.
EDGE = object()


def code_text(pre):
    """A code block's text as the browser lays it out. A highlighter may write each line as
    an element, with a <br> at its end (prism-react-renderer) or without (Expressive Code),
    where markdownify takes a <br> as a hard break and strips a <div>'s indentation."""
    out: list[str] = []
    stack = list(reversed(pre.contents))
    edge = False
    while stack:
        node = stack.pop()
        if node is EDGE:
            edge = True
            continue
        if isinstance(node, Tag) and node.name != "br":
            inside = list(reversed(node.contents))
            stack += [EDGE, *inside, EDGE] if node.name in LINE_TAGS else inside
            continue
        if isinstance(node, Comment):
            continue
        text = "\n" if isinstance(node, Tag) else str(node)
        beside = (node.previous_sibling, node.next_sibling)
        if text.isspace() and not isinstance(node, Tag) and any(s and s.name in LINE_TAGS for s in beside):
            # Markup's own line break beside a line element.
            continue
        if edge and out and not out[-1].endswith("\n"):
            out.append("\n")
        edge = False
        out.append(text)
    return "".join(out)


# The classes of a cell of line numbers: Pygments, Rouge and Hexo, and Chroma.
NUMBER_CELLS = frozenset({"linenos", "gutter", "rouge-gutter", "lntd"})
ROWS = ("tr", "thead", "tbody", "tfoot")


def numbers_lines(cell, code):
    """Whether cell, which holds only digits, numbers the lines of the code in the cell beside
    it. A highlighter's class says so. Without one, the table has this row alone, and cell counts
    up by one, a number to each of two lines or more. Any other digits are the page's own, such
    as a table of status codes or of a program's input and output."""
    if not NUMBER_CELLS.isdisjoint(cell.get("class") or ()):
        return True
    row = cell.parent
    for el in (row, row.parent):
        if (
            el is not None
            and el.name in ROWS
            and (el.find_next_sibling(ROWS) or el.find_previous_sibling(ROWS))
        ):
            return False
    numbers = code_text(cell).split()
    if len(numbers) < 2 or len(numbers[-1]) > 9:
        return False
    first = int(numbers[0][:9])
    if numbers != [str(first + i) for i in range(len(numbers))]:
        return False
    text = code_text(code)
    # Blank lines at the code's end may have numbers or not.
    return len(text.rstrip().splitlines()) <= len(numbers) <= text.count("\n") + 1


def drop_line_numbers(container):
    """Drop each table cell whose pre holds only the line numbers of the code in the pre of the
    cell beside it."""
    cells = {
        id(c): c for pre in container.find_all("pre") if (c := pre.find_parent(["td", "th"])) is not None
    }
    for cell in list(cells.values()):
        beside = [s for s in (cell.find_next_sibling(), cell.find_previous_sibling()) if id(s) in cells]
        if beside and re.fullmatch(r"[\d\s]+", cell.get_text()) and numbers_lines(cell, beside[0]):
            cell.decompose()


# What a Markdown table's cell cannot hold.
CELL_BLOCKS = frozenset({"table", "pre", "blockquote", *HEADINGS})


def tables_of(container):
    """(the tables in container, {id of an element: the nearest table it is in}, the ids of
    the tables that lay out a page). One pass, so nested tables are not read again for each
    table around them."""
    around: dict[int, Tag | None] = {}
    code: set[int] = set()
    tables, data, layout, paragraphs = [], set(), set(), set()
    rows: collections.Counter[int] = collections.Counter()
    for el in container.find_all(True):
        parent = el.parent
        if parent.name == "pre" or id(parent) in code:
            # code_text() reads a table of code lines as it is.
            code.add(id(el))
            continue
        table = parent if parent.name == "table" else around.get(id(parent))
        around[id(el)] = table
        if el.name == "table":
            tables.append(el)
            if el.get("role") in ("presentation", "none"):
                layout.add(id(el))
        if el.name == "tr":
            rows[id(table)] += 1
        elif el.name in ("th", "thead", "caption"):
            data.add(id(table))
        elif el.name in CELL_BLOCKS or id(parent) in paragraphs and el.name == "p":
            layout.add(id(table))
        if el.name == "p":
            paragraphs.add(id(parent))
    layout.update(id(t) for t in tables if rows[id(t)] <= 1)
    return tables, around, layout - data


def unwrap_layout_tables(container):
    """Turn each table that lays out a page, and its rows and cells, into divs. Such a table
    has no th, thead or caption. It has the role presentation or none, or one row, or a cell
    that holds a block a Markdown cell cannot: another table, code, a quote, a heading or
    several paragraphs. A table inside a data table's cell
    becomes divs too, so its text joins the cell's."""
    tables, around, layout = tables_of(container)
    divs = set()
    for table in tables:
        outer = around[id(table)]
        if id(table) in layout or (outer is not None and id(outer) not in divs):
            divs.add(id(table))
    for el in container.find_all(["thead", "tbody", "tfoot", "tr", "td", "th", "caption"]):
        if id(around.get(id(el))) in divs:
            el.name = "div"
    for table in tables:
        if id(table) in divs:
            table.name = "div"


# Superscripts that read right without a tag, as part of the word before them.
PLAIN_SUPERSCRIPTS = frozenset({"st", "nd", "rd", "th", "tm", "sm", "™", "℠", "®", "©"})


# markdownify's type stub leaves out the convert_ methods.
Base: Any = MarkdownConverter


class Converter(Base):
    def process_tag(self, node, parent_tags=None):
        if node.name == "pre":
            return self.convert_pre(node, code_text(node), parent_tags or set())
        return super().process_tag(node, parent_tags)

    def convert_br(self, el, text, parent_tags):
        # A backslash is code inside <code>.
        return "\n" if "_noformat" in parent_tags else super().convert_br(el, text, parent_tags)

    def convert_pre(self, el, text, parent_tags):
        if "_inline" not in parent_tags:
            return super().convert_pre(el, text, parent_tags)
        # A table's cell is one line, so its code is a code span for each line. convert_code()
        # finds the delimiter a line with backticks needs, and moves indentation out of the span.
        lines = [line.rstrip() for line in text.split("\n") if line.strip()]
        spans = [self.convert_code(el, line, set()) if "`" in line else "`%s`" % line for line in lines]
        return " " + "<br>".join(spans) + " "

    def convert_sup(self, el, text, parent_tags):
        # Without the tag, 10<sup>6</sup> reads as 106. A reference in brackets needs none.
        if text.strip().lower() in PLAIN_SUPERSCRIPTS or text.lstrip().startswith("["):
            return text
        return super().convert_sup(el, text, parent_tags)

    def convert_td(self, el, text, parent_tags):
        return super().convert_td(el, text.replace("|", "\\|"), parent_tags)

    def convert_th(self, el, text, parent_tags):
        return super().convert_th(el, text.replace("|", "\\|"), parent_tags)


# A line that opens or closes a fenced code block, in a list item or a quote or outside one.
# A fence has no other backtick on its line, which tells it from a code span.
FENCE = re.compile(r"^(?:[ >]|- |\d+\. )*```[^`\n]*$", re.M)


def tidied(md):
    """md without trailing spaces on its lines, and with no more than one blank line in a row."""
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", md))


def to_markdown(container):
    """container as markdown, tidied outside fenced code. Code keeps its own spaces and
    blank lines: a diff's blank context line is one space. A <br> is a backslash at the
    line's end, which the tidying leaves. The container is changed on the way."""
    drop_line_numbers(container)
    unwrap_layout_tables(container)
    md = Converter(
        heading_style="ATX",
        bullets="-",
        escape_underscores=False,
        escape_asterisks=False,
        newline_style="backslash",
        sub_symbol="<sub>",
        sup_symbol="<sup>",
    ).convert_soup(container)
    # The fences pair in order, so a page's own fences cannot make this rescan the text.
    fences = [line.span() for line in FENCE.finditer(md)]
    out, at = [], 0
    for (start, _), (_, end) in zip(fences[::2], fences[1::2], strict=False):
        out += [tidied(md[at:start]), md[start:end]]
        at = end
    out.append(tidied(md[at:]))
    return "".join(out).strip()
