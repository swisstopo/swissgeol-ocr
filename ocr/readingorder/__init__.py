from __future__ import annotations
import heapq
import itertools
import logging
import math
import statistics
from abc import ABC, abstractmethod
from collections.abc import Callable

import pymupdf
from fastquadtree import RectQuadTreeObjects

from ocr.textline import TextLine
from ocr.util import x_overlap


class ReadingOrderBlock:
    def __init__(self, lines: list[TextLine]):
        self.lines = lines
        self.top = min([line.rect.y0 for line in lines])
        self.left = min([line.rect.x0 for line in lines])
        self.bottom = max([line.rect.y1 for line in lines])
        self.right = max([line.rect.x1 for line in lines])
        self.rect = pymupdf.Rect(self.left, self.top, self.right, self.bottom)

    @property
    def text(self) -> str:
        return " ".join(line.text for line in self.lines)


class ReadingOrderNode(ABC):
    """Abstract base class for a node of the binary reading order tree, with single text lines at the leaves."""

    def __init__(self, rect: pymupdf.Rect, is_column: bool):
        self.rect = rect
        self.area = rect.get_area()
        self.is_column = is_column

    @abstractmethod
    def leaves(self) -> list[TextLine]:
        """Collect the text lines from the leaves of the tree, ordered from left to right."""


class ReadingOrderLeaf(ReadingOrderNode):
    """A leaf node, containing a single text line."""

    def __init__(self, line: TextLine):
        super().__init__(pymupdf.Rect(line.rect), is_column=False)
        self.line = line

    def leaves(self) -> list[TextLine]:
        return [self.line]


class ReadingOrderInnerNode(ReadingOrderNode):
    """An inner node, combining a left and a right child node.

    Inner nodes created by the column pre-processing step (see build_column_trees) are marked with is_column=True, so
    that they can become separate ReadingOrderBlocks in the final result. When a column node is merged with another
    node, the merged node keeps the is_column flag, so that column blocks always remain contiguous.
    """

    def __init__(self, left: ReadingOrderNode, right: ReadingOrderNode, is_column: bool = False):
        super().__init__(pymupdf.Rect(left.rect).include_rect(right.rect), is_column)
        self.left = left
        self.right = right

    def leaves(self) -> list[TextLine]:
        # Avoid "return self.left.leaves() + self.right.leaves()" because greedy merges can create a tree whose depth 
        # grows with the line count, for example in a column with gradually increasing line gaps. Recursively 
        # collecting its leaves can exceed Python's recursion limit.
        lines: list[TextLine] = []
        stack = [self]
        while stack:
            node = stack.pop()
            if isinstance(node, ReadingOrderLeaf):
                lines.append(node.line)
            else:
                stack.extend((node.right, node.left))
        return lines


def line_heights(node: ReadingOrderNode) -> list[float]:
    """The heights of the individual text lines in this node."""
    return [line.rect.height for line in node.leaves()]


def can_merge_into_column(first: ReadingOrderNode, second: ReadingOrderNode) -> bool:
    """Check if two nodes can be combined into an obvious column tree.

    Both nodes must be vertically close, well-aligned (significant horizontal overlap) and the combined bounding box
    must not contain too much "empty" space (e.g. because it covers a large part of a neighbouring column).
    """
    if max(first.rect.y0, second.rect.y0) - min(first.rect.y1, second.rect.y1) > min(line_heights(first) + line_heights(second)):
        # The vertical gap between the two nodes is too large.
        return False

    combined = pymupdf.Rect(first.rect).include_rect(second.rect)
    individual_area = sum(line.rect.get_area() for line in first.leaves() + second.leaves())
    if combined.get_area() > 2 * individual_area:
        # The combined bounding box is too large compared to the individual lines.
        return False

    if x_overlap(first.rect, second.rect) < 0.8 * min(first.rect.width, second.rect.width):
        # The two nodes are not well-aligned horizontally.
        return False

    return True


def build_spatial_index(nodes: list[ReadingOrderNode]) -> RectQuadTreeObjects:
    """Build a spatial index (quadtree) over the bounding boxes of the given nodes.

    Used as a spatial index over all individual lines, for computing the line-intersection penalty in merge_cost.
    """
    all_rects = [node.rect for node in nodes]
    bounds = (
        min(rect.x0 for rect in all_rects),
        min(rect.y0 for rect in all_rects),
        max(rect.x1 for rect in all_rects),
        max(rect.y1 for rect in all_rects),
    )
    index = RectQuadTreeObjects(bounds, capacity=8)
    for node in nodes:
        index.insert((node.rect.x0, node.rect.y0, node.rect.x1, node.rect.y1), node)
    return index


class _PairQueue:
    """Candidate merge pairs, generated lazily via a spatial index and prioritized by the merge cost lower bound.

    Instead of eagerly pushing all O(n²) pairs of initial nodes, only pairs of nodes whose bounding boxes are at
    most a "distance horizon" apart are considered; the horizon starts at the size of the largest text line and is
    doubled whenever it proves insufficient. Only the pairs of one horizon step are in the heap at any time, so
    memory usage stays proportional to the number of spatially close pairs instead of quadratic in the number of
    nodes. Pairs whose nodes have been merged meanwhile become stale and are discarded when popped.

    The horizon is doubled in two cases:
    - The heap contains no more candidates, but nodes remain that could not yet be paired (repeatedly, until the
      horizon covers the entire page).
    - The best candidate pair has a distance of more than half of the current horizon. The pair generation is
      "almost complete" in that case (only pairs with distance < horizon have been generated), so the horizon is
      doubled and the candidates are reevaluated. This avoids merging pairs with a large relative distance
      (where the merge cost lower bound tends to be unreliable) before considering closer pairs.

    Pairs that can never be merged (according to is_mergeable, a pure predicate on the two immutable nodes) are
    already filtered out when the pairs are generated, so that they neither occupy heap space nor trigger exact
    merge cost computations. This keeps the heap small even when no pair can be merged at all (e.g. a grid of
    labels that are vertically separated by more than their heights), where otherwise the horizon would be
    expanded across the whole page and quadratic-sized heaps would be built before giving up.

    Each candidate pair is first pushed with a lower bound on the merge cost as the key (the combined bounding box
    area minus the individual areas; the penalty for intersected lines can only increase the actual merge cost).
    The first time a pair is popped, its exact merge cost is computed and it is pushed back with that exact key.
    Because the exact merge cost of a pair never changes and is bounded from below by the keys of all pairs that
    have not been evaluated yet, a pair that is popped with an exact key has the smallest merge cost of all pairs
    within the current horizon.
    """

    def __init__(
        self,
        nodes: list[ReadingOrderNode],
        index: RectQuadTreeObjects | None,
        is_mergeable: Callable[[ReadingOrderNode, ReadingOrderNode], bool],
        line_median: float = 0.0,
    ):
        self.index = index
        self.is_mergeable = is_mergeable
        self.line_median = line_median
        self.counter = itertools.count()
        self.heap: list[tuple[float, int, ReadingOrderNode, ReadingOrderNode]] = []
        self.exact: dict[tuple[int, int], float] = {}
        self.active: set[ReadingOrderNode] = set()
        if not nodes:
            self.entries = {}
            self.node_index = None
            self.horizon = 0.0
            self.max_horizon = 0.0
            return

        all_rects = [node.rect for node in nodes]
        bounds = (
            min(rect.x0 for rect in all_rects),
            min(rect.y0 for rect in all_rects),
            max(rect.x1 for rect in all_rects),
            max(rect.y1 for rect in all_rects),
        )
        self.node_index = RectQuadTreeObjects(bounds, capacity=8)
        self.entries = {}
        for node in nodes:
            entry = _IndexEntry(node)
            self.entries[id(node)] = entry
            entry.entry_id = self.node_index.insert((node.rect.x0, node.rect.y0, node.rect.x1, node.rect.y1), entry)
            self.active.add(node)

        # Start with a horizon that covers the largest text line, and never more than what covers the whole page.
        max_width = max(rect.width for rect in all_rects)
        max_height = max(rect.height for rect in all_rects)
        self.horizon = max(max_width, max_height)
        self.max_horizon = self.max_horizon = math.hypot(bounds[2] - bounds[0], bounds[3] - bounds[1])
        self._push_pairs()

    def _push(self, first: ReadingOrderNode, second: ReadingOrderNode, key: float) -> None:
        first, second = sorted((first, second), key=id)
        heapq.heappush(self.heap, (key, next(self.counter), first, second))

    def _push_pairs(self) -> None:
        """Generate all pairs of active nodes with distance < the current horizon, and push them to the heap."""
        if self.node_index is None:
            return
        for node in self.active:
            entry = self.entries[id(node)]
            if entry.horizon >= self.horizon:
                # The pairs of this node (with distance < horizon) have already been generated.
                continue
            rect = node.rect
            area = (rect.x0 - self.horizon, rect.y0 - self.horizon, rect.x1 + self.horizon, rect.y1 + self.horizon)
            for item in self.node_index.query(area):
                other = item.obj.node
                if (
                    id(other) > id(node)
                    and other in self.active
                    and entry.horizon <= _distance(node, other) < self.horizon
                    and self.is_mergeable(node, other)
                ):
                    self._push(node, other, _lower_bound(node, other, self.line_median))
            entry.horizon = self.horizon

    def add_node(self, node: ReadingOrderNode) -> None:
        """Register a (newly created) node and push its pairs with all active nodes within the horizon."""
        if self.node_index is not None:
            entry = _IndexEntry(node)
            self.entries[id(node)] = entry
            entry.entry_id = self.node_index.insert((node.rect.x0, node.rect.y0, node.rect.x1, node.rect.y1), entry)
        self.active.add(node)
        if self.node_index is not None and self.horizon > 0:
            rect = node.rect
            area = (rect.x0 - self.horizon, rect.y0 - self.horizon, rect.x1 + self.horizon, rect.y1 + self.horizon)
            for item in self.node_index.query(area):
                other = item.obj.node
                if (
                    other is not node
                    and other in self.active
                    and _distance(node, other) < self.horizon
                    and self.is_mergeable(node, other)
                ):
                    self._push(node, other, _lower_bound(node, other, self.line_median))
            self.entries[id(node)].horizon = self.horizon

    def remove_node(self, node: ReadingOrderNode) -> None:
        """Unregister a node that has been merged into another node (its pairs become stale)."""
        self.active.discard(node)
        if self.node_index is not None:
            entry = self.entries.pop(id(node))
            self.node_index.delete(entry.entry_id)

    def _double_horizon(self) -> bool:
        """Double the distance horizon and generate the newly covered pairs (unless the page is covered already)."""
        if self.node_index is None or self.horizon >= self.max_horizon:
            return False
        self.horizon = min(2 * self.horizon, self.max_horizon)
        self._push_pairs()
        return True

    def pop_best(self) -> tuple[tuple[ReadingOrderNode, ReadingOrderNode] | None, float]:
        """Pop the remaining mergeable pair with the smallest merge cost (None if there is no mergeable pair)."""
        while True:
            while self.heap:
                key, _, first, second = heapq.heappop(self.heap)
                if first not in self.active or second not in self.active:
                    # Stale pair: at least one of the nodes has already been merged into another node.
                    continue
                pair_key = (id(first), id(second))
                cost = self.exact.pop(pair_key, None)
                if cost is None:
                    # First time this pair is popped: the key is only a lower bound on the merge cost.
                    if _distance(first, second) > self.horizon / 2 and self._double_horizon():
                        # The horizon might be too small to reliably identify the best pair: double the horizon,
                        # then reevaluate which pair to select (this pair is pushed back with its lower bound).
                        self._push(first, second, key)
                        continue
                    cost = merge_cost(*insertion_order(first, second), index=self.index, line_median=self.line_median)
                    # Push the pair back with its exact merge cost as the key, so that it is popped again once no
                    # other pair can possibly beat it anymore (unless it becomes stale in the meantime).
                    self.exact[pair_key] = cost
                    self._push(first, second, cost)
                    continue
                if math.isinf(cost):
                    # This pair is not mergeable (treated as having an infinite merge cost). Pairs with an exact
                    # key always precede pairs with a lower-bound key, so any other exact-cost pair that is still
                    # in the heap must also have an infinite cost, but more mergeable pairs may still be generated
                    # when the horizon is doubled.
                    if self._double_horizon():
                        continue
                    return None, math.inf
                return (first, second), cost
            if len(self.active) <= 1 or not self._double_horizon():
                return None, math.inf


class _IndexEntry:
    """Bookkeeping for a node in the spatial index: the entry id (for efficient removal) and the largest distance
    horizon for which the pairs of this node have already been generated."""

    __slots__ = ("node", "entry_id", "horizon")

    def __init__(self, node: ReadingOrderNode):
        self.node = node
        self.entry_id = -1
        self.horizon = 0.0


def _distance(first: ReadingOrderNode, second: ReadingOrderNode) -> float:
    """Distance between the bounding boxes of two nodes (0 if they overlap or touch)."""
    dx = max(first.rect.x0 - second.rect.x1, second.rect.x0 - first.rect.x1, 0)
    dy = max(first.rect.y0 - second.rect.y1, second.rect.y0 - first.rect.y1, 0)
    return math.hypot(dx, dy)


def _padded_area(rect: pymupdf.Rect, line_median: float) -> float:
    """Area of a rect, inflated by `line_median` in both dimensions.

    Padding the bounding box of a merged node with the typical line size favours compact, roughly square blocks
    (such as text columns) over unrealistically wide or flat ones (such as two lines from adjacent columns):
    the inflation term grows with the perimeter of the box, so stretching a box in one dimension costs more.
    """
    return (rect.width + line_median) * (rect.height + line_median)


def _lower_bound(first: ReadingOrderNode, second: ReadingOrderNode, line_median: float) -> float:
    """Lower bound on the merge cost of a pair of nodes (the penalty for intersected lines can only increase it).

    Computed as the padded area of the combined bounding box minus the padded areas of the individual nodes, using
    pure arithmetic (without constructing an intermediate pymupdf.Rect, which is expensive).
    """
    x0 = min(first.rect.x0, second.rect.x0)
    y0 = min(first.rect.y0, second.rect.y0)
    x1 = max(first.rect.x1, second.rect.x1)
    y1 = max(first.rect.y1, second.rect.y1)
    return (
        (x1 - x0 + line_median) * (y1 - y0 + line_median)
        - (first.rect.width + line_median) * (first.rect.height + line_median)
        - (second.rect.width + line_median) * (second.rect.height + line_median)
    )


def build_column_trees(
    leaf_nodes: list[ReadingOrderNode],
    index: RectQuadTreeObjects | None = None,
    line_median: float = 0.0,
) -> list[ReadingOrderNode]:
    """Pre-processing step: combine obvious columns into fixed binary trees.

    Uses the same greedy merge logic as build_reading_order_tree: repeatedly combine the two nodes with the smallest
    merge cost, as long as they satisfy the column conditions (see can_merge_into_column). The node with the higher
    top coordinate (y0) goes on the left branch and the node with the lower top coordinate on the right branch. The
    resulting trees are marked with is_column=True, so that they can become the ReadingOrderBlocks that are returned
    by the sort_lines method. When no more merging is possible, the list of all trees constructed so far is returned.
    """
    nodes = list(leaf_nodes)
    queue = _PairQueue(nodes, index, lambda first, second: can_merge_into_column(first, second), line_median)
    while len(nodes) > 1:
        best_pair, _ = queue.pop_best()
        if best_pair is None:
            break
        first, second = best_pair
        left, right = insertion_order(first, second)
        nodes.remove(first)
        nodes.remove(second)
        queue.remove_node(first)
        queue.remove_node(second)
        merged = ReadingOrderInnerNode(left, right, is_column=True)
        nodes.append(merged)
        queue.add_node(merged)
    return nodes


def insertion_order(first: ReadingOrderNode, second: ReadingOrderNode) -> tuple[ReadingOrderNode, ReadingOrderNode]:
    """Order two nodes by reading order, so that the node that comes later in the reading order is returned second.

    If the nodes are horizontally next to each other (y-coordinates overlap, x-coordinates don't), the node with the
    lower x-coordinates comes first. Otherwise, the node with the higher top coordinate (y0) comes first.
    """
    if first.rect.y0 < second.rect.y1 and second.rect.y0 < first.rect.y1 and (
        first.rect.x1 <= second.rect.x0 or second.rect.x1 <= first.rect.x0
    ):
        # The y-coordinates of both bounding boxes overlap and the x-coordinates don't, so these nodes are
        # horizontally next to each other: the one with the lower x coordinates comes first.
        if first.rect.x1 <= second.rect.x0:
            return first, second
        return second, first

    # The node with the higher top coordinate (y0) comes first,
    # the node with the lower top coordinate comes later.
    if first.rect.y0 <= second.rect.y0:
        return first, second
    return second, first


def merge_cost(
    first: ReadingOrderNode,
    second: ReadingOrderNode,
    index: RectQuadTreeObjects | None = None,
    line_median: float = 0.0,
) -> float:
    """Padded area of the bounding box around both nodes, minus the padded areas of the individual nodes.

    The padding (see _padded_area) biases the greedy merge towards compact, square-ish blocks instead of very wide
    or very flat ones. Negative values are possible (when the bounding boxes overlap) and preferred. Additionally,
    the bounding box areas of all lines that intersect the combined bounding box, but are not contained (as leaves)
    in first or second, are added as a penalty (using the spatial index over all individual lines). A line only
    counts towards this penalty if the y-coordinate of its midpoint is between combined.y0 and combined.y1, and if
    it is either entirely above the last text line in second, or not entirely to the right of the last text line in
    second.
    """
    combined = pymupdf.Rect(first.rect).include_rect(second.rect)
    cost = (
        _padded_area(combined, line_median)
        - _padded_area(first.rect, line_median)
        - _padded_area(second.rect, line_median)
    )
    if index is not None:
        last_line = second.leaves()[-1]
        contained = set(id(line) for line in first.leaves() + second.leaves())
        for item in index.query((combined.x0, combined.y0, combined.x1, combined.y1)):
            line = item.obj.line
            midpoint_y = (line.rect.y0 + line.rect.y1) / 2
            if id(line) not in contained and combined.y0 <= midpoint_y <= combined.y1 and (
                line.rect.y1 <= last_line.rect.y0 or line.rect.x0 < last_line.rect.x1
            ):
                cost += _padded_area(line.rect, line_median)
    return cost


def build_reading_order_tree(
    nodes: list[ReadingOrderNode],
    index: RectQuadTreeObjects | None = None,
    line_median: float = 0.0,
) -> ReadingOrderNode:
    """Combine the given nodes into a single binary tree.

    Repeatedly, the two nodes are combined where the padded area of the bounding box around both nodes minus the
    padded areas of the individual nodes is smallest (negative values allowed and preferred, i.e. overlapping nodes
    take priority). The node with the higher top coordinate (y0) becomes the left branch and the node with the lower
    top coordinate becomes the right branch.

    Instead of evaluating all pairs of nodes in every merge round, a priority queue of candidate pairs is
    maintained incrementally across merges (see _PairQueue): pairs are popped in order of increasing lower bound
    on the merge cost, and a pair whose exact merge cost cannot be beaten by any other pair anymore is merged
    next, without ever computing the exact merge cost of most pairs.
    """
    queue = _PairQueue(nodes, index, lambda first, second: True, line_median)
    while len(nodes) > 1:
        best_pair, _ = queue.pop_best()
        if best_pair is None:
            break
        first, second = best_pair
        left, right = insertion_order(first, second)
        nodes.remove(first)
        nodes.remove(second)
        queue.remove_node(first)
        queue.remove_node(second)
        merged = ReadingOrderInnerNode(left, right, is_column=False)
        nodes.append(merged)
        queue.add_node(merged)
    return nodes[0]


def collect_blocks(node: ReadingOrderNode) -> list[ReadingOrderBlock]:
    """Collect the reading order blocks from a binary tree.

    Subtrees that were created by the column pre-processing step (is_column=True) each become a separate
    ReadingOrderBlock; individual lines that were not grouped into any column each become their own
    ReadingOrderBlock.
    """
    blocks = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.is_column or isinstance(current, ReadingOrderLeaf):
            blocks.append(ReadingOrderBlock(current.leaves()))
        else:
            stack.extend((current.right, current.left))
    return blocks


def sort_lines(text_lines: list[TextLine]) -> list[ReadingOrderBlock]:
    if not text_lines:
        return []
    leaf_nodes = [ReadingOrderLeaf(line) for line in text_lines]
    index = build_spatial_index(leaf_nodes)
    # Median of min(width, height) over all lines: the typical line size, used to pad bounding boxes in the merge
    # cost so that compact, square-ish blocks are preferred over unrealistically wide or flat ones.
    line_median = statistics.median(min(line.rect.width, line.rect.height) for line in text_lines)
    columns = build_column_trees(leaf_nodes, index, line_median)
    tree = build_reading_order_tree(columns, index, line_median)
    return collect_blocks(tree)
