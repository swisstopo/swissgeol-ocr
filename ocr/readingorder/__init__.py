from __future__ import annotations
import statistics

import pymupdf
from fastquadtree import RectQuadTreeObjects

from ocr.textline import TextLine
from ocr.util import x_overlap
from ocr.readingorder.queue import _PairQueue, insertion_order
from ocr.readingorder.tree import (
    ReadingOrderNode,
    ReadingOrderLeaf,
    ReadingOrderInnerNode,
    build_spatial_index,
)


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


def can_merge_into_column(first: ReadingOrderNode, second: ReadingOrderNode) -> bool:
    """Check if two nodes can be combined into an obvious column tree.

    Both nodes must be vertically close, well-aligned (significant horizontal overlap) and the combined bounding box
    must not contain too much "empty" space (e.g. because it covers a large part of a neighbouring column).
    """
    if max(first.rect.y0, second.rect.y0) - min(first.rect.y1, second.rect.y1) > min(first.line_heights() + second.line_heights()):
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

    Unlike in build_reading_order_tree, merges whose combined bounding box intersects another line are not allowed
    at all here (infinite merge cost): such a line (e.g. a short indented label like "(moraine)") must be merged
    into the column at its correct vertical position first, instead of being appended at the end of the column.
    """
    nodes = list(leaf_nodes)
    queue = _PairQueue(
        nodes, index, lambda first, second: can_merge_into_column(first, second), line_median,
        allow_intersected_lines=False,
    )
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
