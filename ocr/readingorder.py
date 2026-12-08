from __future__ import annotations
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
        return self.left.leaves() + self.right.leaves()


def line_heights(node: ReadingOrderNode) -> list[float]:
    """The heights of the individual text lines in this node."""
    return [line.rect.height for line in node.leaves()]


def can_merge_into_column(first: ReadingOrderNode, second: ReadingOrderNode) -> bool:
    """Check if two nodes can be combined into an obvious column tree.

    Both nodes must be vertically close, well-aligned (significant horizontal overlap) and the combined bounding box
    must not contain too much "empty" space (e.g. because it covers a large part of a neighbouring column).
    """
    if max(first.rect.y0, second.rect.y0) - min(first.rect.y1, second.rect.y1) > min(line_heights(first) + line_heights(second)) / 2:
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
    """Build a spatial index (quadtree) over the bounding boxes of the given nodes."""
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


def _query_box(node: ReadingOrderNode, bound: float) -> pymupdf.Rect:
    """Bounding box of the given node, expanded such that its area equals the given bound (if possible).

    The merge cost of any pair is bounded from below by the area of the combined bounding box (the penalty for
    intersected lines can only increase the cost), so a pair containing this node can only achieve a merge cost
    below the bound if the other node's bounding box intersects this query box. The node is expanded by the same
    amount in all four directions (horizontally and vertically), so any pair whose combined bounding box covers a
    smaller area than the bound is guaranteed to be found. While the bound is still infinite (i.e. no pair has
    been evaluated yet), an infinite query box is used, so all pairs are generated.
    """
    rect = node.rect
    if math.isinf(bound):
        return pymupdf.Rect(-math.inf, -math.inf, math.inf, math.inf)
    if bound <= rect.get_area():
        # The node's bounding box already covers a larger area than the bound, so the combined bounding box of
        # every pair containing this node still intersects the node's bounding box (even if the boxes of the two
        # nodes overlap, in which case the merge cost may be negative).
        return rect
    # Expand the node by the same margin m on all four sides until its area equals the bound:
    # (width + 2m) * (height + 2m) = bound  =>  m = (sqrt((w+h)^2 + 4*(bound - w*h)) - (w+h)) / 2
    w, h = rect.width, rect.height
    margin = (math.sqrt((w + h) ** 2 + 4 * (bound - w * h)) - (w + h)) / 2 if (w + h) > 0 else math.inf
    return pymupdf.Rect(rect.x0 - margin, rect.y0 - margin, rect.x1 + margin, rect.y1 + margin)


def build_column_trees(leaf_nodes: list[ReadingOrderNode], index: RectQuadTreeObjects | None = None) -> list[ReadingOrderNode]:
    """Pre-processing step: combine obvious columns into fixed binary trees.

    Uses the same greedy merge logic as build_reading_order_tree: repeatedly combine the two nodes with the smallest
    merge cost, as long as they satisfy the column conditions (see can_merge_into_column). The node with the higher
    top coordinate (y0) goes on the left branch and the node with the lower top coordinate on the right branch. The
    resulting trees are marked with is_column=True, so that they can become the ReadingOrderBlocks that are returned
    by the sort_lines method. When no more merging is possible, the list of all trees constructed so far is returned.
    """
    nodes = list(leaf_nodes)
    spatial_index = build_spatial_index(nodes)
    while len(nodes) > 1:
        best_pair, _ = _find_best_pair(nodes, spatial_index, index, lambda first, second: can_merge_into_column(first, second))
        if best_pair is None:
            break
        first, second = best_pair
        left, right = insertion_order(first, second)
        nodes.remove(first)
        nodes.remove(second)
        spatial_index.delete_by_object(first)
        spatial_index.delete_by_object(second)
        merged = ReadingOrderInnerNode(left, right, is_column=True)
        nodes.append(merged)
        spatial_index.insert((merged.rect.x0, merged.rect.y0, merged.rect.x1, merged.rect.y1), merged)
    return nodes


def _find_best_pair(
    nodes: list[ReadingOrderNode],
    spatial_index: RectQuadTreeObjects,
    index: RectQuadTreeObjects | None,
    is_mergeable: Callable[[ReadingOrderNode, ReadingOrderNode], bool] = lambda first, second: True,
) -> tuple[tuple[ReadingOrderNode, ReadingOrderNode] | None, float]:
    """Find the mergeable pair of nodes with the smallest merge cost.

    The candidate pairs are generated with a spatial index over the current nodes (see _candidate_pairs), which
    only generates pairs of spatially near nodes, and they are processed in order of increasing lower bound on the
    merge cost (the combined bounding box area minus the individual areas). Because the merge cost of a pair is
    bounded from below by this lower bound (the penalty for intersected lines can only increase the cost), the
    search can stop as soon as the lower bound of the next candidate is not smaller than the best merge cost found
    so far, so most pairs never need their exact merge cost computed.
    """
    best_pair = None
    best_cost = math.inf
    # Generate the candidate pairs with the spatial index, sorted by the lower bound on their merge cost. The
    # query box of each node is expanded such that its area equals the current best cost (see _query_box), so
    # that only pairs that could potentially achieve a lower merge cost are generated.
    candidates = sorted(
        _candidate_pairs(nodes, spatial_index, bound=best_cost),
        key=lambda pair: _lower_bound(pair[0], pair[1]),
    )
    for first, second in candidates:
        if _lower_bound(first, second) >= best_cost:
            # Since the candidates are sorted by this lower bound on the merge cost, no remaining pair can beat
            # the best cost found so far.
            break
        if not is_mergeable(first, second):
            continue
        cost = merge_cost(*insertion_order(first, second), index=index)
        if cost < best_cost:
            best_cost = cost
            best_pair = (first, second)
            # Re-generate the candidates with the improved bound, so that pairs that can no longer beat the bound
            # are not considered anymore.
            candidates = sorted(
                _candidate_pairs(nodes, spatial_index, bound=best_cost),
                key=lambda pair: _lower_bound(pair[0], pair[1]),
            )
    return best_pair, best_cost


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


def _candidate_pairs(nodes: list[ReadingOrderNode], spatial_index: RectQuadTreeObjects, bound: float) -> set[tuple[ReadingOrderNode, ReadingOrderNode]]:
    """Generate the candidate merge pairs that could potentially achieve a merge cost below the given bound.

    The spatial index is queried with the query box of each node (see _query_box), and any two nodes whose query
    boxes intersect become a candidate pair, so no pair that could beat the bound is missed. While the bound is
    still infinite (i.e. no pair has been evaluated yet), an infinite query box is used, so all pairs are
    generated.
    """
    candidates = set()
    for node in nodes:
        query_box = _query_box(node, bound)
        for item in spatial_index.query((query_box.x0, query_box.y0, query_box.x1, query_box.y1)):
            other = item.obj
            if other is not node:
                pair = (node, other) if id(node) < id(other) else (other, node)
                candidates.add(pair)
    return candidates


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

    Instead of evaluating all pairs of nodes, a spatial index over the current nodes is used to generate only
    pairs of spatially near nodes (see _find_best_pair), and pairs whose combined bounding box area already
    exceeds the best merge cost found so far are skipped without computing their exact merge cost.
    """
    spatial_index = build_spatial_index(nodes)
    while len(nodes) > 1:
        best_pair, _ = _find_best_pair(nodes, spatial_index, index)
        if best_pair is None:
            break
        first, second = best_pair
        left, right = insertion_order(first, second)
        nodes.remove(first)
        nodes.remove(second)
        spatial_index.delete_by_object(first)
        spatial_index.delete_by_object(second)
        merged = ReadingOrderInnerNode(left, right, is_column=False)
        nodes.append(merged)
        spatial_index.insert((merged.rect.x0, merged.rect.y0, merged.rect.x1, merged.rect.y1), merged)
    return nodes[0]


def collect_blocks(node: ReadingOrderNode) -> list[ReadingOrderBlock]:
    """Collect the reading order blocks from a binary tree.

    Subtrees that were created by the column pre-processing step (is_column=True) each become a separate
    ReadingOrderBlock; individual lines that were not grouped into any column each become their own
    ReadingOrderBlock.
    """
    if node.is_column or isinstance(node, ReadingOrderLeaf):
        return [ReadingOrderBlock(node.leaves())]
    return collect_blocks(node.left) + collect_blocks(node.right)


def sort_lines(text_lines: list[TextLine]) -> list[ReadingOrderBlock]:
    if not text_lines:
        return []
    leaf_nodes = [ReadingOrderLeaf(line) for line in text_lines]
    index = build_spatial_index(leaf_nodes)
    columns = build_column_trees(leaf_nodes, index)
    tree = build_reading_order_tree(columns, index)
    return collect_blocks(tree)
