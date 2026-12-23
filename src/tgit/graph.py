"""The drawing of `git log --graph`: text only, nothing about repositories.

The commits come in topological order (no commit before all its children). Between two of
them, the history read so far is waiting for some commits that are still to come. These
are the LANES, left to right, one vertical line each:

    order: M S B A       M = merge of B and S; B and S both have parent A

    *   M      lanes before: []      after: [B, S]
    |\\         (the row after a merge opens a lane for the second parent)
    | * S      lanes before: [B, S]  after: [B, A]
    * | B      lanes before: [B, A]  after: [A]     (A is awaited once, not twice)
    |/         (rows that lead each line left to its lane's new place)
    * A        lanes before: [A]     after: []

So each commit is one step: put "*" in its lane (a new lane on the right if nobody awaits
it), replace it by its parents, and draw rows until every line has reached its lane.

A lane n belongs at screen column 2n. While lines are on the way there, a list of TARGETS
says for each screen column which lane the line in it is going to (-1: no line).

Git has several special rules that only matter for giving exactly its bytes. They are
marked "Git rule". Only commits with at most two parents are drawn.
"""


def draw(commits, blank_between):
    """Yield the graph's lines for `commits`: [(id, parent ids, text lines)].

    The order must be topological. The first text line goes beside the "*", the others
    beside the rows below. `blank_between` puts an empty graph row between two commits, as
    the default log format does.
    """
    graph = _Graph()
    for number, (oid, parents, text) in enumerate(commits):
        parents = list(dict.fromkeys(parents))  # a parent named twice is one line
        assert len(parents) <= 2
        step = _Step(oid, parents, graph.lanes, graph.second)
        following = commits[number + 1 : number + 3]
        indent, root_row = graph.indent_root(oid, parents, step, following)
        rows = []  # (graph, text); all of one commit's rows are padded to one width
        if root_row:
            rows.append((root_row, ""))
        elif blank_between and number:
            rows.append(("| " * len(graph.lanes), ""))  # Git rule: this commit's width
        if rows:
            graph.opened = graph.slid = None  # the previous commit's last row is not above
        width = step.width + indent  # Git rule: the indent widens all rows from "*" on
        yield from (row.ljust(step.width) + after for row, after in rows)
        yield graph.commit_row(oid, step, indent).ljust(width) + text[0]

        below, opened, slid = [], None, None
        if len(parents) == 2:
            below.append(_merge_row(oid, parents, graph.lanes, step))
            opened = step.index if step.added > 0 else None
        targets = step.targets
        while any(lane >= 0 and lane != column // 2 for column, lane in enumerate(targets)):
            row, targets, slid = _slide(targets)
            below.append(row)
            opened = None
        rest = text[1:]
        if len(rest) > len(below):  # plain "| " rows carry the text that is left over
            below += ["| " * len(step.lanes)] * (len(rest) - len(below))
            opened = slid = None
        for row, after in zip(below, rest + [""] * len(below)):
            yield row.ljust(width) + after

        graph.lanes, graph.second = step.lanes, step.second
        graph.opened, graph.slid = opened, slid


class _Graph:
    """What one commit's drawing leaves behind for the next."""

    def __init__(self):
        self.lanes = []  # ids of the commits awaited, left to right
        self.second = set()  # those awaited as the second parent of a merge
        # About the last row printed, which decides how a line continues below it:
        self.opened = None  # a merge row that pushed lanes right: the merge's lane
        self.slid = None  # a sliding row: its targets
        # Roots printed in a row, and whether that run started with two roots (0 or 1).
        self.roots = self.cascade = 0

    def indent_root(self, oid, parents, step, following):
        """(columns to shift this commit's "*" right, extra row above it or None).

        Git rule: a commit without parents, followed by a commit that is not in its line
        of history, is shifted right, so the two don't look connected. Several such roots
        step further right each time, starting over after four columns of two.
        """
        if (
            parents
            or oid in self.second  # it hangs on a merge's side line already
            or not following
            or (following[0][0] in step.lanes and not self.roots)
        ):
            self.roots = self.cascade = 0
            return 0, None
        next_is_root = len(following) > 1 and not following[0][1]
        if next_is_root and not self.roots:
            self.cascade = 1
        if not next_is_root and self.roots and self.roots % 4 == 0:
            self.cascade = 0
        self.roots += 1
        row = None
        if oid in self.lanes and not self.cascade:  # first lead the line across with "\"
            row = "".join(" \\ " if lane == oid else "| " for lane in self.lanes)
        return (self.roots - self.cascade) % 4 * 2, row

    def commit_row(self, oid, step, indent):
        """The row with "*": every other lane goes straight on, or finishes a slant."""
        row, seen = "", False
        lanes = self.lanes if oid in self.lanes else [*self.lanes, oid]
        for number, lane in enumerate(lanes):
            column = 2 * number
            if lane == oid:
                seen = True
                row += " " * indent + "* "
            elif seen and step.added == 1:  # Git rule: keep the slant of the row above
                row += "\\ " if self.opened is not None and self.opened < number else "| "
            elif (  # Git rule: a line that is still sliding left is drawn "/" beside "*"
                self.slid is not None
                and column + 1 < len(self.slid)
                and self.slid[column + 1] == number
                and column < len(step.targets)
                and step.targets[column] < number
            ):
                row += "/ "
            else:
                row += "| "
        return row


class _Step:
    """How the lanes change at one commit.

    lanes, second: as in _Graph, after the commit
    index:   the commit's lane
    targets: for each screen column below "*", the lane its line is going to
    width:   columns the text is padded to
    added:   for a merge: 1 if the second line pushes the lanes on the right further
             right, -1 if it joins the line next to it at once, else 0
    left:    a merge whose first parent is awaited in a lane to the left
    """

    def __init__(self, oid, parents, lanes, second):
        self.lanes, self.second = [], set()
        self.index = lanes.index(oid) if oid in lanes else len(lanes)
        self.targets = [-1] * (2 * (len(lanes) + len(parents)) + 4)
        self.width = self.added = 0
        self.left = False
        for lane in lanes if oid in lanes else [*lanes, oid]:
            if lane != oid:
                self._place(lane)
                if lane in second:
                    self.second.add(lane)
                continue
            for number, parent in enumerate(parents):
                if number == 0 and len(parents) == 2:
                    self._place_first_of_merge(parent)
                else:
                    self._place(parent)
                if number == 1:
                    self.second.add(parent)
            if not parents:
                self.width += 2  # the "*" still takes its columns
        while self.targets and self.targets[-1] < 0:
            self.targets.pop()

    def _lane_of(self, oid):
        if oid not in self.lanes:  # a commit is awaited only once
            self.lanes.append(oid)
        return self.lanes.index(oid)

    def _place(self, oid):
        """Give the next line on the screen its target."""
        lane = self._lane_of(oid)
        if self.added > 0 and self.targets[self.width - 2] == lane:
            # Git rule: the second parent's lane is the very next line: join them at once.
            self.added = -1
        else:
            self.targets[self.width] = lane
            self.width += 2

    def _place_first_of_merge(self, oid):
        lane = self._lane_of(oid)
        distance = self.index - lane
        if distance > 0:  # the merge row starts with "/" towards that lane
            self.left = True
            self.targets[self.width - (2 * distance - 3 if distance > 1 else 1)] = lane
        else:
            self.added = 1
            self.targets[self.width] = lane
            self.width += 2


def _merge_row(oid, parents, lanes, step):
    """The row under a merge's "*", where its two lines part."""
    row, seen, past_first = "", False, False
    for number, lane in enumerate(lanes if oid in lanes else [*lanes, oid]):
        if lane == oid:
            seen = True
            if step.left:
                row += "/| "
            else:
                row += "|\\ " if step.added > 0 else "|\\"
        elif seen:
            row += "\\ " if step.added > 0 else "| "
        else:
            row += "|"
            if not step.left or number != step.index - 1:  # that column has the "/"
                row += "_" if past_first else " "  # Git rule: "_" leads to the first parent
        past_first = past_first or lane == parents[0]
    return row


def _slide(targets):
    """One row that moves lines left: (row, targets for the next row, targets of this one).

    Each line not at its lane moves one column, or two to cross a line to another lane.
    Lines heading for the same lane merge. Git rule: the first line that has far to go is
    drawn flat, "_", over the lines between.
    """
    after = [-1] * len(targets)
    flat_column = flat_lane = -1
    for column, lane in enumerate(targets):
        if lane < 0:
            continue
        if column == 2 * lane:
            after[column] = lane
            continue
        if after[column - 1] < 0:
            to = column - 1
        elif after[column - 1] == lane:
            continue  # merged into its left neighbour
        else:
            to = column - 2  # cross that line
        after[to] = lane
        if flat_column == -1:
            flat_column, flat_lane = to + 1, lane
            for between in range(2 * lane + 3, column - 2, 2):
                after[between] = lane
    drawn = after[:]
    if after[-1] < 0:
        after.pop()

    row, flat = "", False
    for column, lane in enumerate(after):
        if lane < 0:
            row += " "
        elif column == 2 * lane:
            row += "|"
        elif lane == flat_lane and column != flat_column - 1:
            if column != 2 * lane + 3:  # the flat part is only drawn, not carried down
                after[column] = -1
            flat = True
            row += "_"
        else:
            if flat and column < flat_column:
                after[column] = -1
            row += "/"
    return row, after, drawn
