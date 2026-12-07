import pymupdf
import re


def is_digitally_born(page: pymupdf.Page) -> bool:
    """Returns whether the page is identified as digitally born.
    
    A page is digitally born as soon as it has a bounding boxes of type "fill-text" or "stroke-text"
    unless all such boxes are covered by a single image.
    
    The exception deals with cases such as:
    - XWQE17I800_bp_19851224_Tiefenbrunnen-2.pdf (deep wells), page 2
    - MTPE17I800_bp_19770101_Lostorf-3.pdf (deep wells), pages 1-8
    where text from OCR is actually defined as "fill-text" (instead of "ignore-text") and then covered
    by the image.
    
    Additionally, a page that does not have any image, is always identified as digitally born. 
    """
    bboxes = page.get_bboxlog()

    text_bbox_union = pymupdf.Rect()
    all_text_covered = False
    has_image = False

    for boxType, coordinates in bboxes:
        rectangle = pymupdf.Rect(coordinates)
        # Empty rectangle that should be ignored occurs sometimes, e.g. SwissGeol 44191 page 37.
        if (boxType == "fill-text" or boxType == "stroke-text") and not rectangle.is_empty:
            all_text_covered = False
            text_bbox_union = text_bbox_union | rectangle
        if boxType == "fill-image" or boxType == "fill-imgmask":
            has_image = True
            if rectangle.contains(text_bbox_union):
                all_text_covered = True

    return not (has_image and (text_bbox_union.is_empty or all_text_covered))


def x_overlap(rect1: pymupdf.Rect, rect2: pymupdf.Rect) -> float:  # noqa: D103
    """Calculate the x overlap between two rectangles.

    Args:
        rect1 (pymupdf.Rect): First rectangle.
        rect2 (pymupdf.Rect): Second rectangle.

    Returns:
        float: The x overlap between the two rectangles.
    """
    if (rect1.x0 < rect2.x1) and (rect2.x0 < rect1.x1):
        return min(rect1.x1, rect2.x1) - max(rect1.x0, rect2.x0)
    else:
        return 0

def fast_intersection(rect1: pymupdf.Rect, rect2: pymupdf.Rect) -> bool:
    """Returns whether there is a non-empty intersection between both given rectangles.

    A significantly faster implementation compared to the pymupdf method Rect.intersects().
    See also https://github.com/pymupdf/PyMuPDF/issues/4527.

    Args:
        rect1 (pymupdf.Rect): First rectangle.
        rect2 (pymupdf.Rect): Second rectangle.

    Returns:
        bool: True if there is a non-empty intersection between the two rectangles.
    """
    return (rect1.x0 < rect2.x1) and (rect2.x0 < rect1.x1) and (rect1.y0 < rect2.y1) and (rect2.y0 < rect1.y1)



def copy_ocgs_to_new_doc(src_doc: pymupdf.Document, target_doc: pymupdf.Document):
    src_cat = src_doc.pdf_catalog()
    oc_prop_type, oc_prop_val = src_doc.xref_get_key(src_cat, "OCProperties")
    if oc_prop_type == "null":
        return target_doc  # Source PDF has no OCGs

    # 1. Collect all source OCG xrefs and their metadata
    src_ocgs = src_doc.get_ocgs()  # {src_xref: {'name': ..., 'intent': ..., 'on': ...}}
    if not src_ocgs:
        return target_doc

    # 2. Find all grafted OCG xrefs in target_doc
    target_ocgs_by_name = {}
    for xref in range(1, target_doc.xref_length()):
        if target_doc.xref_get_key(xref, "Type")[1] == "/OCG":
            raw_name = target_doc.xref_get_key(xref, "Name")[1]
            target_ocgs_by_name.setdefault(raw_name, []).append(xref)

    # 3. Build a mapping: {src_xref: target_xref}
    # Note: If duplicate layer names exist, they are matched in creation/xref order
    xref_map = {}
    for src_xref in sorted(src_ocgs.keys()):
        raw_name = src_doc.xref_get_key(src_xref, "Name")[1]
        if raw_name in target_ocgs_by_name and target_ocgs_by_name[raw_name]:
            xref_map[src_xref] = target_ocgs_by_name[raw_name].pop(0)
        else:
            # Edge case: OCG existed in /OCProperties but wasn't referenced on any page,
            # so insert_pdf() didn't copy it. Recreate it manually:
            info = src_ocgs[src_xref]
            new_xref = target_doc.add_ocg(info["name"], on=info["on"])
            xref_map[src_xref] = new_xref

    # 4. Resolve the full /OCProperties dictionary string from src_doc
    if oc_prop_type == "xref":
        oc_prop_xref = int(oc_prop_val.split()[0])
        oc_dict_str = src_doc.xref_object(oc_prop_xref)
    else:
        oc_dict_str = oc_prop_val

    # 5. Replace all "src_xref 0 R" references with "target_xref 0 R"
    def replace_xref(match):
        old_id = int(match.group(1))
        new_id = xref_map.get(old_id, old_id)
        return f"{new_id} 0 R"

    new_oc_dict_str = re.sub(r"\b(\d+)\s+0\s+R\b", replace_xref, oc_dict_str)

    # 6. Attach the translated /OCProperties to target_doc's catalog
    target_cat = target_doc.pdf_catalog()
    new_oc_prop_xref = target_doc.get_new_xref()
    target_doc.update_object(new_oc_prop_xref, new_oc_dict_str)
    target_doc.xref_set_key(target_cat, "OCProperties", f"{new_oc_prop_xref} 0 R")
