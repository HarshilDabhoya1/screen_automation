"""
tree_walker.py

Serialises an AT-SPI2 accessible object tree into a plain Python dict
that can be JSON-encoded.

Each node looks like:
{
  "id":       "3/0/2",           # path from desktop root: "app_idx/child/..."
  "role":     "push button",
  "name":     "Open",
  "desc":     "",
  "states":   ["enabled", "focusable", "sensitive", "visible", "showing"],
  "pos":      {"x": 100, "y": 200},   # desktop-absolute coordinates
  "size":     {"w": 80,  "h": 30},
  "text":     "Open",                 # only if queryText() works
  "value":    0.5,                    # only if queryValue() works (sliders etc.)
  "children": [ ... ]
}

Depth is capped at MAX_DEPTH to avoid infinite recursion in badly-behaved
AT implementations (some apps have circular trees).
"""

import pyatspi
import logging

log = logging.getLogger(__name__)

MAX_DEPTH      = 20     # maximum tree depth to traverse
MAX_CHILDREN   = 256    # maximum children per node (guard against huge menus)
MAX_TEXT_LEN   = 4096   # truncate long text content at this length


# ── Role filter ─────────────────────────────────────────────────────────────
#
# Roles we want to keep in the serialised tree.
# Decorative / layout-only roles are excluded to keep the JSON compact.

_INCLUDE_ROLES = {
    pyatspi.ROLE_APPLICATION,
    pyatspi.ROLE_FRAME,
    pyatspi.ROLE_DIALOG,
    pyatspi.ROLE_ALERT,
    pyatspi.ROLE_WINDOW,
    pyatspi.ROLE_PUSH_BUTTON,
    pyatspi.ROLE_TOGGLE_BUTTON,
    pyatspi.ROLE_CHECK_BOX,
    pyatspi.ROLE_RADIO_BUTTON,
    pyatspi.ROLE_MENU,
    pyatspi.ROLE_MENU_BAR,
    pyatspi.ROLE_MENU_ITEM,
    pyatspi.ROLE_CHECK_MENU_ITEM,
    pyatspi.ROLE_RADIO_MENU_ITEM,
    pyatspi.ROLE_TEXT,
    pyatspi.ROLE_ENTRY,
    pyatspi.ROLE_PASSWORD_TEXT,
    pyatspi.ROLE_COMBO_BOX,
    pyatspi.ROLE_LIST,
    pyatspi.ROLE_LIST_ITEM,
    pyatspi.ROLE_TREE,
    pyatspi.ROLE_TREE_ITEM,
    pyatspi.ROLE_TABLE,
    pyatspi.ROLE_TABLE_CELL,
    pyatspi.ROLE_TABLE_COLUMN_HEADER,
    pyatspi.ROLE_TABLE_ROW_HEADER,
    pyatspi.ROLE_SPIN_BUTTON,
    pyatspi.ROLE_SLIDER,
    pyatspi.ROLE_SCROLL_BAR,
    pyatspi.ROLE_SCROLL_PANE,
    pyatspi.ROLE_TOOL_BAR,
    pyatspi.ROLE_TOOL_TIP,
    pyatspi.ROLE_LABEL,
    pyatspi.ROLE_LINK,
    pyatspi.ROLE_IMAGE,
    pyatspi.ROLE_TAB,
    pyatspi.ROLE_TAB_LIST,
    pyatspi.ROLE_STATUS_BAR,
    pyatspi.ROLE_PROGRESS_BAR,
    pyatspi.ROLE_HEADER,
    pyatspi.ROLE_HEADING,
    pyatspi.ROLE_PANEL,
    pyatspi.ROLE_SEPARATOR,
    pyatspi.ROLE_VIEWPORT,
    pyatspi.ROLE_DOCUMENT_FRAME,
    pyatspi.ROLE_DOCUMENT_WEB,
    pyatspi.ROLE_SECTION,
    pyatspi.ROLE_PARAGRAPH,
    pyatspi.ROLE_NOTIFICATION,
    pyatspi.ROLE_POPUP_MENU,
    pyatspi.ROLE_PAGE_TAB,
    pyatspi.ROLE_PAGE_TAB_LIST,
}


# ── Helpers ──────────────────────────────────────────────────────────────────

def _safe_name(acc) -> str:
    try:
        return acc.name or ""
    except Exception:
        return ""


def _safe_desc(acc) -> str:
    try:
        return acc.description or ""
    except Exception:
        return ""


def _safe_role_name(acc) -> str:
    try:
        return acc.getRoleName() or "unknown"
    except Exception:
        return "unknown"


def _safe_states(acc) -> list:
    try:
        state_set = acc.getState()
        return [pyatspi.stateToString(s)
                for s in state_set.getStates()]
    except Exception:
        return []


def _safe_extents(acc) -> tuple:
    """Returns (x, y, w, h) in desktop-absolute coordinates, or None."""
    try:
        comp    = acc.queryComponent()
        extents = comp.getExtents(pyatspi.DESKTOP_COORDS)
        return (extents.x, extents.y, extents.width, extents.height)
    except NotImplementedError:
        return None
    except Exception:
        return None


def _safe_text(acc) -> str | None:
    try:
        txt = acc.queryText()
        raw = txt.getText(0, -1) or ""
        if len(raw) > MAX_TEXT_LEN:
            raw = raw[:MAX_TEXT_LEN] + "…"
        return raw
    except NotImplementedError:
        return None
    except Exception:
        return None


def _safe_value(acc) -> float | None:
    try:
        val = acc.queryValue()
        return val.currentValue
    except NotImplementedError:
        return None
    except Exception:
        return None


# ── Core serialiser ──────────────────────────────────────────────────────────

def serialize_node(acc, path: str = "0", depth: int = 0) -> dict | None:
    """
    Recursively serialise an accessible node.
    Returns None if the node should be skipped.
    """
    if depth > MAX_DEPTH:
        return None

    try:
        role = acc.getRole()
    except Exception:
        return None

    # Skip roles we don't care about (layout containers, decorations …)
    # but always include if we are near the top of the tree (depth < 3)
    if depth >= 3 and role not in _INCLUDE_ROLES:
        return None

    node: dict = {
        "id":   path,
        "role": _safe_role_name(acc),
        "name": _safe_name(acc),
        "desc": _safe_desc(acc),
        "states": _safe_states(acc),
    }

    extents = _safe_extents(acc)
    if extents:
        node["pos"]  = {"x": extents[0], "y": extents[1]}
        node["size"] = {"w": extents[2], "h": extents[3]}

    text = _safe_text(acc)
    if text is not None:
        node["text"] = text

    value = _safe_value(acc)
    if value is not None:
        node["value"] = round(value, 4)

    # Recurse into children
    children = []
    try:
        child_count = acc.childCount
        if child_count > MAX_CHILDREN:
            child_count = MAX_CHILDREN
        for i in range(child_count):
            try:
                child = acc.getChildAtIndex(i)
                if child is None:
                    continue
                child_node = serialize_node(child, f"{path}/{i}", depth + 1)
                if child_node is not None:
                    children.append(child_node)
            except Exception as e:
                log.debug("Error accessing child %d of %s: %s", i, path, e)
    except Exception as e:
        log.debug("Error getting children of %s: %s", path, e)

    if children:
        node["children"] = children

    return node


def serialize_app(app_acc, app_index: int) -> dict:
    """
    Serialise an entire accessible application.
    Returns a dict with top-level app metadata + the full window tree.
    """
    pid  = -1
    try:
        pid = app_acc.get_process_id()
    except Exception:
        pass

    toolkit = ""
    try:
        toolkit = app_acc.toolkitName or ""
    except Exception:
        pass

    return {
        "name":    _safe_name(app_acc),
        "pid":     pid,
        "toolkit": toolkit,
        "tree":    serialize_node(app_acc, str(app_index), depth=0),
    }
