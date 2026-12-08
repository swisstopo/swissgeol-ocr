from __future__ import annotations
import heapq
import itertools
import logging
import math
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
    """Candidate merge pairs, maintained incrementally across merges and prioritized by the merge cost lower bound.

    All pairs between the initial nodes are pushed once, in order of increasing lower bound on the merge cost (the
    combined bounding box area minus the individual areas; the penalty for intersected lines can only increase the
    actual merge cost). When two nodes are merged, the pairs for the newly created node are added (one pair per
    remaining node); pairs whose nodes have been merged meanwhile become stale and are discarded when popped, so
    every pair is generated exactly once over the whole greedy merge process (O(n²) pair generations in total,
    instead of O(n²) per merge round).

    The first time a pair is popped (with a lower-bound key), its exact merge cost is computed and it is pushed
    back with that exact key. Because the exact merge cost of a pair never changes and is bounded from below by
    the keys of all pairs that have not been evaluated yet, a pair that is popped with an exact key is guaranteed
    to have the smallest merge cost of all remaining pairs.
    """

    def __init__(
        self,
        nodes: list[ReadingOrderNode],
        index: RectQuadTreeObjects | None,
        is_mergeable: Callable[[ReadingOrderNode, ReadingOrderNode], bool],
    ):
        self.index = index
        self.is_mergeable = is_mergeable
        self.counter = itertools.count()
        self.heap: list[tuple[float, int, ReadingOrderNode, ReadingOrderNode]] = []
        self.exact: dict[tuple[int, int], float] = {}
        self.active: set[ReadingOrderNode] = set()
        for node in nodes:
            self.add_node(node)

    def _push(self, first: ReadingOrderNode, second: ReadingOrderNode, key: float) -> None:
        first, second = sorted((first, second), key=id)
        heapq.heappush(self.heap, (key, next(self.counter), first, second))

    def add_node(self, node: ReadingOrderNode) -> None:
        """Register a (newly created) node and push its pairs with all currently active nodes."""
        for other in self.active:
            self._push(node, other, _lower_bound(node, other))
        self.active.add(node)

    def remove_node(self, node: ReadingOrderNode) -> None:
        """Unregister a node that has been merged into another node (its pairs become stale)."""
        self.active.discard(node)

    def pop_best(self) -> tuple[tuple[ReadingOrderNode, ReadingOrderNode] | None, float]:
        """Pop the remaining mergeable pair with the smallest merge cost (None if there is no mergeable pair)."""
        while self.heap:
            key, _, first, second = heapq.heappop(self.heap)
            if first not in self.active or second not in self.active:
                # Stale pair: at least one of the nodes has already been merged into another node.
                continue
            pair_key = (id(first), id(second))
            cost = self.exact.pop(pair_key, None)
            if cost is None:
                # First time this pair is popped: the key is only a lower bound on the merge cost.
                if not self.is_mergeable(first, second):
                    continue
                cost = merge_cost(*insertion_order(first, second), index=self.index)
                # Push the pair back with its exact merge cost as the key, so that it is popped again once no
                # other pair can possibly beat it anymore (unless it becomes stale in the meantime).
                self.exact[pair_key] = cost
                self._push(first, second, cost)
                continue
            if math.isinf(cost):
                # There is no mergeable pair left (non-mergeable pairs are treated as having an infinite merge
                # cost, and all other pairs have become stale).
                return None, math.inf
            return (first, second), cost
        return None, math.inf


def _lower_bound(first: ReadingOrderNode, second: ReadingOrderNode) -> float:
    """Lower bound on the merge cost of a pair of nodes (the penalty for intersected lines can only increase it).

    Computed as the area of the combined bounding box minus the individual areas, using pure arithmetic (without
    constructing an intermediate pymupdf.Rect, which is expensive).
    """
    x0 = min(first.rect.x0, second.rect.x0)
    y0 = min(first.rect.y0, second.rect.y0)
    x1 = max(first.rect.x1, second.rect.x1)
    y1 = max(first.rect.y1, second.rect.y1)
    return (x1 - x0) * (y1 - y0) - first.area - second.area


def build_column_trees(leaf_nodes: list[ReadingOrderNode], index: RectQuadTreeObjects | None = None) -> list[ReadingOrderNode]:
    """Pre-processing step: combine obvious columns into fixed binary trees.

    Uses the same greedy merge logic as build_reading_order_tree: repeatedly combine the two nodes with the smallest
    merge cost, as long as they satisfy the column conditions (see can_merge_into_column). The node with the higher
    top coordinate (y0) goes on the left branch and the node with the lower top coordinate on the right branch. The
    resulting trees are marked with is_column=True, so that they can become the ReadingOrderBlocks that are returned
    by the sort_lines method. When no more merging is possible, the list of all trees constructed so far is returned.
    """
    nodes = list(leaf_nodes)
    queue = _PairQueue(nodes, index, lambda first, second: can_merge_into_column(first, second))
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
        first.rect.x1 < second.rect.x0 or second.rect.x1 < first.rect.x0
    ):
        # The y-coordinates of both bounding boxes overlap and the x-coordinates don't, so these nodes are
        # horizontally next to each other: the one with the lower x coordinates comes first.
        if first.rect.x1 < second.rect.x0:
            return first, second
        return second, first

    # The node with the higher top coordinate (y0) comes first,
    # the node with the lower top coordinate comes later.
    if first.rect.y0 <= second.rect.y0:
        return first, second
    return second, first


def merge_cost(first: ReadingOrderNode, second: ReadingOrderNode, index: RectQuadTreeObjects | None = None) -> float:
    """Area of the bounding box around both nodes, minus the sum of the areas of the individual nodes.

    Negative values are possible (when the bounding boxes overlap) and preferred. Additionally, the bounding box
    areas of all lines that intersect the combined bounding box, but are not contained (as leaves) in first or
    second, are added as a penalty (using the spatial index over all individual lines). A line only counts towards
    this penalty if the y-coordinate of its midpoint is between combined.y0 and combined.y1, and if it is either
    entirely above the last text line in second, or not entirely to the right of the last text line in second.
    """
    combined = pymupdf.Rect(first.rect).include_rect(second.rect)
    cost = combined.get_area() - first.area - second.area
    if index is not None:
        last_line = second.leaves()[-1]
        contained = set(id(line) for line in first.leaves() + second.leaves())
        for item in index.query((combined.x0, combined.y0, combined.x1, combined.y1)):
            line = item.obj.line
            midpoint_y = (line.rect.y0 + line.rect.y1) / 2
            if id(line) not in contained and combined.y0 <= midpoint_y <= combined.y1 and (
                line.rect.y1 <= last_line.rect.y0 or line.rect.x0 < last_line.rect.x1
            ):
                cost += line.rect.get_area()
    return cost


def build_reading_order_tree(nodes: list[ReadingOrderNode], index: RectQuadTreeObjects | None = None) -> ReadingOrderNode:
    """Combine the given nodes into a single binary tree.

    Repeatedly, the two nodes are combined where the area of the bounding box around both nodes minus the sum of the
    areas of the individual nodes is smallest (negative values allowed and preferred, i.e. overlapping nodes take
    priority). The node with the higher top coordinate (y0) becomes the left branch and the node with the lower top
    coordinate becomes the right branch.

    Instead of evaluating all pairs of nodes in every merge round, a priority queue of candidate pairs is
    maintained incrementally across merges (see _PairQueue): pairs are popped in order of increasing lower bound
    on the merge cost, and a pair whose exact merge cost cannot be beaten by any other pair anymore is merged
    next, without ever computing the exact merge cost of most pairs.
    """
    queue = _PairQueue(nodes, index, lambda first, second: True)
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
    columns = build_column_trees(leaf_nodes, index)
    tree = build_reading_order_tree(columns, index)
    return collect_blocks(tree)
