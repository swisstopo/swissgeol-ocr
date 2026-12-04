from __future__ import annotations

import itertools
from abc import ABC, abstractmethod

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


def build_spatial_index(leaf_nodes: list[ReadingOrderNode]) -> RectQuadTreeObjects:
    """Build a spatial index (quadtree) over the bounding boxes of all individual lines."""
    all_rects = [node.rect for node in leaf_nodes]
    bounds = (
        min(rect.x0 for rect in all_rects),
        min(rect.y0 for rect in all_rects),
        max(rect.x1 for rect in all_rects),
        max(rect.y1 for rect in all_rects),
    )
    index = RectQuadTreeObjects(bounds, capacity=8)
    for node in leaf_nodes:
        index.insert((node.rect.x0, node.rect.y0, node.rect.x1, node.rect.y1), node)
    return index


def build_column_trees(leaf_nodes: list[ReadingOrderNode], index: RectQuadTreeObjects | None = None) -> list[ReadingOrderNode]:
    """Pre-processing step: combine obvious columns into fixed binary trees.

    Uses the same greedy merge logic as build_reading_order_tree: repeatedly combine the two nodes with the smallest
    merge cost, as long as they satisfy the column conditions (see can_merge_into_column). The node with the higher
    top coordinate (y0) goes on the left branch and the node with the lower top coordinate on the right branch. The
    resulting trees are marked with is_column=True, so that they can become the ReadingOrderBlocks that are returned
    by the sort_lines method. When no more merging is possible, the list of all trees constructed so far is returned.
    """
    nodes = list(leaf_nodes)
    while len(nodes) > 1:
        mergeable = [
            (first, second)
            for first, second in itertools.combinations(nodes, 2)
            if can_merge_into_column(first, second)
        ]
        if not mergeable:
            break
        first, second = min(
            mergeable, key=lambda pair: merge_cost(*insertion_order(*pair), index=index)
        )
        left, right = insertion_order(first, second)
        nodes.remove(first)
        nodes.remove(second)
        nodes.append(ReadingOrderInnerNode(left, right, is_column=True))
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
    """
    while len(nodes) > 1:
        first, second = min(
            itertools.combinations(nodes, 2), key=lambda pair: merge_cost(*insertion_order(*pair), index=index)
        )
        left, right = insertion_order(first, second)
        nodes.remove(first)
        nodes.remove(second)
        nodes.append(ReadingOrderInnerNode(left, right, is_column=False))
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
