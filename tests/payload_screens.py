"""Realistic full screens (uiautomator XML shape) for payload-size tests (#35)."""

from __future__ import annotations

from xml.sax.saxutils import quoteattr


def node(cls, bounds, text="", rid="", desc="", inner="", **flags):
    attrs = {
        "index": "0", "text": text,
        "resource-id": f"com.example.app:id/{rid}" if rid else "",
        "class": f"android.{cls}", "package": "com.example.app", "content-desc": desc,
        "checkable": "false", "checked": "false", "clickable": "false", "enabled": "true",
        "focusable": "false", "focused": "false", "scrollable": "false",
        "long-clickable": "false", "password": "false", "selected": "false",
        "bounds": bounds,
    }
    attrs.update({k: "true" if v else "false" for k, v in flags.items()})
    head = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
    return f"<node {head}>{inner}</node>" if inner else f"<node {head} />"


def _hierarchy(inner):
    root = node("widget.FrameLayout", "[0,0][1080,2400]", inner=inner)
    return f"<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation=\"0\">{root}</hierarchy>"


def _app_bar(title):
    return (node("widget.ImageButton", "[0,120][140,260]", desc="Navigate up", clickable=True)
            + node("widget.TextView", "[160,150][700,230]", text=title, rid="toolbar_title")
            + node("widget.ImageButton", "[800,120][940,260]", desc="Search", clickable=True)
            + node("widget.ImageButton", "[940,120][1080,260]", desc="More options",
                   clickable=True))


def _bottom_nav():
    return "".join(
        node("view.View", f"[{i * 270},2220][{(i + 1) * 270},2400]", clickable=True,
             inner=node("widget.TextView", f"[{i * 270 + 60},2310][{i * 270 + 210},2360]", text=t))
        for i, t in enumerate(("Home", "Orders", "Reports", "Profile")))


def _row(i, title, detail, price):
    y = 460 + i * 170
    return node("view.View", f"[0,{y}][1080,{y + 160}]", clickable=True, inner=(
        node("widget.ImageView", f"[30,{y + 30}][130,{y + 130}]", rid="thumbnail")
        + node("widget.TextView", f"[160,{y + 25}][760,{y + 80}]", text=title, rid="item_title")
        + node("widget.TextView", f"[160,{y + 85}][760,{y + 135}]", text=detail, rid="item_detail")
        + node("widget.TextView", f"[800,{y + 50}][920,{y + 110}]", text=price, rid="item_price")
        + node("widget.Button", f"[940,{y + 40}][1060,{y + 120}]", desc=f"Add {title}",
               clickable=True)))


def catalog_screen():
    items = ["Espresso", "Cappuccino", "Flat white", "Cold brew", "Croissant", "Bagel",
             "Orange juice", "Green tea", "Brownie", "Sandwich"]
    rows = "".join(_row(i, t, f"In stock: {20 - i} units", f"${i + 2}.50")
                   for i, t in enumerate(items))
    tabs = "".join(node("widget.TextView", f"[{i * 270},300][{(i + 1) * 270},400]", text=t,
                        clickable=True, selected=i == 0)
                   for i, t in enumerate(("Drinks", "Food", "Combos", "All")))
    return _hierarchy(_app_bar("Catalog") + tabs
                      + node("widget.ScrollView", "[0,440][1080,2200]", rid="list",
                             inner=rows, scrollable=True) + _bottom_nav())


def checkout_screen():
    lines = "".join(
        node("widget.TextView", f"[40,{420 + i * 110}][760,{500 + i * 110}]", text=t)
        + node("widget.TextView", f"[800,{420 + i * 110}][1040,{500 + i * 110}]", text=p)
        for i, (t, p) in enumerate((("2 x Espresso", "$5.00"), ("1 x Bagel", "$7.50"),
                                    ("1 x Green tea", "$9.50"), ("Subtotal", "$22.00"),
                                    ("Tax", "$1.76"), ("Total", "$23.76"))))
    methods = "".join(
        node("widget.RadioButton", f"[40,{1200 + i * 130}][1040,{1310 + i * 130}]", text=t,
             clickable=True, checkable=True, checked=i == 0)
        for i, t in enumerate(("Cash", "Card", "Bank transfer")))
    form = (node("widget.EditText", "[40,1620][1040,1760]", text="Customer name",
                 rid="customer", clickable=True, focusable=True)
            + node("widget.Switch", "[40,1800][1040,1900]", text="Print receipt",
                   clickable=True, checkable=True, checked=True)
            + node("widget.Button", "[40,1960][520,2100]", text="Save for later", clickable=True)
            + node("widget.Button", "[560,1960][1040,2100]", text="Charge $23.76",
                   clickable=True))
    return _hierarchy(_app_bar("Checkout") + lines + methods + form + _bottom_nav())
