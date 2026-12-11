from __future__ import annotations
from abc import ABC, abstractmethod

import pymupdf
from fastquadtree import RectQuadTreeObjects

from ocr.textline import TextLine


class ReadingOrderNode(ABC):
    """Abstract base class for a node of the binary reading order tree, with single text lines at the leaves."""

    def __init__(self, rect: pymupdf.Rect, is_column: bool):
        self.rect = rect
        self.area = rect.get_area()
        self.is_column = is_column

    @abstractmethod
    def leaves(self) -> list[TextLine]:
        """Collect the text lines from the leaves of the tree, ordered from left to right."""

    def line_heights(self) -> list[float]:
        """The heights of the individual text lines in this node."""
        return [line.rect.height for line in self.leaves()]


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
