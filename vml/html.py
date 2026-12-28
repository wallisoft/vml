"""
VML -> HTML: one self-contained page per form.

The form is read exactly as the desktop engine reads it (the Lua parser, into SQLite), then each control
becomes an element. Canvas forms are absolutely positioned and their anchors become CSS, so they move and
stretch as the browser window resizes. Layout panels map to flexbox and CSS grid; DockPanel's
carve-the-space rule is rebuilt with nested flexboxes. Lua scripts run in the browser (Lua 5.4 compiled to
WebAssembly, via Wasmoon) against a JavaScript Vml() that speaks the same commands.
"""
import html
import json
import os
import re
from pathlib import Path

from .registry import anchor_set, colour, num, thickness
from .store import LUA_DIR, Store

# Wasmoon (Lua in WebAssembly), bundled so pages work offline. Beside the package from source; at the top of a
# compiled build (like the Lua files).
WEB_DIR = next((d for d in (Path(__file__).resolve().parent / "web", Path(__file__).resolve().parent.parent / "web")
                if (d / "glue.wasm").is_file()), Path(__file__).resolve().parent / "web")

WASMOON = "https://cdn.jsdelivr.net/npm/wasmoon@1.16.0/+esm"
SQLJS = "https://cdn.jsdelivr.net/npm/sql.js@1.13.0/dist/"      # SQLite in WebAssembly, for pages that use a database
MAX_DATABASE = 16_000_000        # a SQLite file bigger than this isn't put inside a page
MENU_H = 26
WEIGHTS = {"Thin": 100, "ExtraLight": 200, "Light": 300, "Normal": 400, "Medium": 500, "SemiBold": 600,
           "Bold": 700, "ExtraBold": 800, "Black": 900}
EVENT_NAMES = ("OnClick", "TextChanged", "SelectionChanged", "OnKeyDown", "OnKeyUp", "OnPointerPressed",
               "OnPointerReleased", "OnPointerMoved", "OnLostFocus", "OnGotFocus", "OnChecked", "OnOpened", "OnDoubleClick", "OnTick",
               "ValueChanged")
FIT = {"Fill": "fill", "UniformToFill": "cover", "None": "none"}        # Image.Stretch -> CSS object-fit
EMBED_LIMIT = 2_000_000          # a picture file smaller than this goes inside the page, so the page stays one file
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".bmp": "image/bmp",
        ".svg": "image/svg+xml", ".webp": "image/webp"}


def css_id(name):
    return "v_" + re.sub(r"[^A-Za-z0-9_]", "_", str(name))


def esc(s):
    return html.escape(str(s or ""), quote=True)


class Page:
    def __init__(self, vml_path, project=None, base_dir=None):
        self.path = Path(vml_path)
        self.base = Path(base_dir) if base_dir else self.path.parent      # where the form's pictures are
        rows, props, scripts = Store(":memory:").parse_form(str(vml_path))
        self.rows = rows
        self.props = props
        self.scripts = scripts
        self.by_id = {r[0]: r for r in rows}
        self.kids = {}
        for cid, parent_id, ctype, name in rows:
            self.kids.setdefault(parent_id, []).append(cid)
        self.handlers = []                 # (element id, event, handler, control name)
        self.names = {}                    # control name -> element id
        from . import styles as _styles
        self.styles = {r[3]: _styles.parse(self.props.get(r[0], {}).get("Content", "")) for r in rows if r[2] == "Style"}
        self.state_rules = []              # :hover and friends, from Class and Style (vml/styles.py)
        self.menus = {}                    # ContextMenu name -> html
        self.modules = []                  # a project's modules: Lua every script can use
        from .projects import project_for
        project = project or project_for(self.path)
        self.project = project
        self.project_name = project.name if project is not None else ""
        if project is not None:
            for rel in project.modules:
                try:
                    self.modules.append({"name": rel, "code": project.absolute(rel).read_text(encoding="utf-8-sig", errors="replace")})
                except OSError:
                    pass

    def link_pass(self, wp, scripts):
        """The pass a page that uses Link goes out with: the one saved in the form, or else this computer's own
        if it has a Pro licence. "" otherwise: its links are then on the relay's free allowance. (vml/link.py)"""
        stamped = str(wp.get("LinkPass") or "")
        if stamped.startswith("VP1-"):
            return stamped
        if os.environ.get("VML_NO_LINK_PASS") or not any(re.search(r"""["'](Link(Pair)?|SignIn|PushSend|OnPush)["']""", s["code"]) for s in scripts.values()):
            return ""
        try:
            from . import licence
            return licence.link_pass()
        except Exception:
            return ""

    def sources(self):
        """The controls that fill themselves: [{name, src, db}]."""
        return [{"name": self.by_id[c][3], "src": self.props[c]["ItemsSource"], "db": self.props[c].get("Database", "")}
                for c in self.props if str(self.props[c].get("ItemsSource") or "").strip() and c in self.by_id]

    def uses_data(self):
        """Does this page need a database engine? Yes if anything fills itself from a query, or a script asks one."""
        code = "\n".join(c or "" for _, c in self.scripts.values()) + "\n".join(m["code"] for m in self.modules)
        return bool(self.sources()) or bool(re.search(r"""["'](Db[A-Z]\w+|SqlQuery|SqlExecute|Requery)["']""", code))

    def uses_markdown(self, wp=None):
        """Does this page show Markdown? Yes for a MarkdownView or MarkdownEditor, a script that shows some or opens
        the help, or Terms in the app bar (they open in the page)."""
        code = "\n".join(c or "" for _, c in self.scripts.values()) + "\n".join(m["code"] for m in self.modules)
        return any(r[2] in ("MarkdownView", "MarkdownEditor") for r in self.rows) or \
            bool(re.search(r"""["'](ShowMarkdown|EditMarkdown|Help)["']""", code)) or bool(wp and wp.get("Terms") and
                                                                                    str(wp.get("AppBar", "")).lower() in ("true", "1", "yes"))

    def marked(self):
        """marked (MIT), which turns Markdown into HTML in the page."""
        js = (WEB_DIR / "marked.min.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
        return f"<script>{js}</script>"

    def databases(self):
        """The project's SQLite files, to travel inside the page: {name: {file, data (base64), hash}}."""
        import base64
        import hashlib
        out = {}
        named = dict(self.project.databases) if self.project is not None else {}
        win = next((r for r in self.rows if r[2] == "Window"), None)
        # A form by itself can have databases too: Database= on its window names SQLite files beside it (commas
        # between). Each goes by its file's name without the ending: Database=scores.sqlite is "scores", and
        # Vml("DbOpen", "scores", "sqlite:scores.sqlite") opens it here and on the desktop alike.
        for file in [f.strip() for f in str(self.props.get(win[0], {}).get("Database") or "").split(",")] if win else []:
            if re.fullmatch(r"[A-Za-z_]\w*\.(db|sqlite|s3db)", file):
                named.setdefault(file.rsplit(".", 1)[0], "sqlite:" + file)
        folder = self.project.folder if self.project is not None else self.base
        for name, address in named.items():
            kind, _, rest = address.partition(":")
            rel = rest.strip() if kind.strip().lower() == "sqlite" else address.strip()
            if "=" in rel or kind.strip().lower() == "odbc":
                continue                                    # ODBC: there is no such thing in a web page
            file = Path(rel) if Path(rel).is_absolute() else folder / rel
            try:
                if file.stat().st_size > MAX_DATABASE:
                    continue
                raw = file.read_bytes()
            except OSError:
                raw = b""                                   # not made yet: it starts empty in the page, as it would on disk
            out[name] = {"file": file.name, "data": base64.b64encode(raw).decode(),
                         "hash": hashlib.sha1(raw).hexdigest()[:12] if raw else "new"}
        return out

    def app_tags(self, wp):
        """The app's version and icon, where a browser's tab and the phone app look for them."""
        out = ""
        if str(wp.get("Version") or "").strip():
            out += f'<meta name="app-version" content="{esc(str(wp["Version"]).strip())}">\n'
        if str(wp.get("AndroidPackage") or "").strip():              # its own name as an Android app, if its maker chose one (vml/apk.py)
            out += f'<meta name="android-package" content="{esc(str(wp["AndroidPackage"]).strip())}">\n'
        if str(wp.get("AndroidKey") or "").strip():                  # and which key it was last exported with
            out += f'<meta name="android-key" content="{esc(str(wp["AndroidKey"]).strip())}">\n'
        icon = self.picture(wp.get("Icon"))
        if icon:
            out += f'<link rel="icon" href="{esc(icon)}">\n<link rel="apple-touch-icon" href="{esc(icon)}">\n'
        return out

    def picture(self, src):
        """An Image's Source for the page: a small file beside the form goes inside the page itself."""
        src = str(src or "").strip()
        if not src or src.startswith(("data:", "http://", "https://")):
            return src
        file = Path(src) if Path(src).is_absolute() else self.base / src
        try:
            if file.suffix.lower() in MIME and file.stat().st_size <= EMBED_LIMIT:
                import base64
                return f"data:{MIME[file.suffix.lower()]};base64,{base64.b64encode(file.read_bytes()).decode()}"
        except OSError:
            pass
        return src

    # ------------------------------------------------------------------ styles

    def style(self, p, ctype):
        css = []
        if p.get("Background") and ctype not in ("Rectangle",):
            css.append(f"background:{colour(p['Background'])}")
        if p.get("Fill"):
            css.append(f"background:{colour(p['Fill'])}")
        if p.get("Foreground"):
            css.append(f"color:{colour(p['Foreground'])}")
        if p.get("FontSize"):
            css.append(f"font-size:{int(num(p['FontSize'], 13))}px")
        if p.get("FontWeight"):
            css.append(f"font-weight:{WEIGHTS.get(p['FontWeight'], 400)}")
        if p.get("FontFamily"):
            css.append(f"font-family:{p['FontFamily']}")
        brush = p.get("BorderBrush") or p.get("Stroke")
        width = p.get("BorderThickness") or p.get("StrokeThickness")
        if (brush or width) and ctype != "Frame":
            l, t, r, b = thickness(width or "1")
            css.append(f"border-style:solid;border-color:{colour(brush or '#808080')};border-width:{t}px {r}px {b}px {l}px")
        if p.get("CornerRadius"):
            css.append(f"border-radius:{int(num(str(p['CornerRadius']).split(',')[0]))}px")
        start = p.get("Fill") or (p.get("Background") if ctype != "Rectangle" else "")
        if start and p.get("GradientTo"):
            from . import styles as _styles
            css.append(f"background:{_styles.gradient(start, p['GradientTo'], p.get('GradientDirection'))}")
        if p.get("Shadow") not in (None, ""):
            from . import styles as _styles
            drop = _styles.shadow_level(p.get("Shadow"), p.get("ShadowColour"), p.get("ShadowStyle"), p.get("Background") or p.get("Fill"))
            if drop:
                css.append(f"box-shadow:{drop}")
        if p.get("Opacity") not in (None, "") and num(p.get("Opacity"), 100) < 100:
            css.append(f"opacity:{max(0, num(p.get('Opacity'), 100)) / 100:g}")
        if p.get("Padding"):
            l, t, r, b = thickness(p["Padding"])
            css.append(f"padding:{t}px {r}px {b}px {l}px")
        if p.get("Margin"):
            l, t, r, b = thickness(p["Margin"])
            css.append(f"margin:{t}px {r}px {b}px {l}px")
        if str(p.get("IsVisible", "true")).lower() == "false":
            css.append("display:none")
        return css

    def size(self, p):
        css = []
        for prop, key in (("Width", "width"), ("Height", "height"), ("MinWidth", "min-width"), ("MinHeight", "min-height"),
                          ("MaxWidth", "max-width"), ("MaxHeight", "max-height")):
            v = p.get(prop)
            if v not in (None, "", "Auto", "NaN"):
                css.append(f"{key}:{int(num(v))}px")
        return css

    def placed(self, p, parent_type, ref):
        """How a child sits in its parent: absolutely (Canvas, Frame) with anchors as CSS, or in the flow."""
        if parent_type not in ("Canvas", "Frame"):
            return self.size(p)
        x, y = int(num(p.get("Canvas.Left"))), int(num(p.get("Canvas.Top")))
        has_w = p.get("Width") not in (None, "", "Auto")
        has_h = p.get("Height") not in (None, "", "Auto")
        w, h = int(num(p.get("Width"))), int(num(p.get("Height")))
        a = anchor_set(p.get("Anchor"))
        css = ["position:absolute"]
        if "Center" in a and has_w and has_h:              # kept in the middle of its parent, whatever its size
            return css + [f"left:calc(50% - {w // 2}px)", f"top:calc(50% - {h // 2}px)", f"width:{w}px", f"height:{h}px"]
        if "Left" in a and "Right" in a and ref and has_w:
            css += [f"left:{x}px", f"right:{int(ref[0] - x - w)}px"]
        elif "Right" in a and ref and has_w:
            css += [f"right:{int(ref[0] - x - w)}px", f"width:{w}px"]
        else:
            css += [f"left:{x}px"] + ([f"width:{w}px"] if has_w else [])
        if "Top" in a and "Bottom" in a and ref and has_h:
            css += [f"top:{y}px", f"bottom:{int(ref[1] - y - h)}px"]
        elif "Bottom" in a and ref and has_h:
            css += [f"bottom:{int(ref[1] - y - h)}px", f"height:{h}px"]
        else:
            css += [f"top:{y}px"] + ([f"height:{h}px"] if has_h else [])
        return css

    # ------------------------------------------------------------------ elements

    def render(self, cid, parent_type=None, ref=None, extra_css=()):
        _, _, ctype, name = self.by_id[cid]
        p = self.props.get(cid, {})
        eid = css_id(name)
        self.names[name] = eid
        for ev in EVENT_NAMES:
            if p.get(ev) and ctype != "Window":
                self.handlers.append((eid, ev, p[ev], name))
        css = self.style(p, ctype) + self.placed(p, parent_type, ref) + list(extra_css)
        styled = ""
        hover = [(k, colour(p[n])) for n, k in (("HoverBackground", "background"), ("HoverForeground", "color")) if p.get(n)]
        if p.get("Class") or p.get("Style") or hover:       # shared styles, then its own CSS: after the rest, so they win
            from . import styles as _styles
            merged = _styles.merge({"hover": hover} if hover else {},
                                   *[self.styles.get(c) for c in _styles.classes(p.get("Class"))], _styles.parse(p.get("Style")))
            css += [f"{k}:{v}".replace('"', "'") for k, v in merged.get("", {}).items()]
            rules = _styles.web_rules(f"#{eid}", merged)
            if rules:                                       # (its own tag, so a change at run time replaces it)
                self.state_rules.append(f'<style id="vs_{eid}">{rules}</style>')
            styled = (f' data-class="{esc(p["Class"])}"' if p.get("Class") else "") + (f' data-style="{esc(p["Style"])}"' if p.get("Style") else "")
        disabled = " disabled" if str(p.get("IsEnabled", "true")).lower() == "false" else ""
        tip = f' title="{esc(p["ToolTip"])}"' if p.get("ToolTip") else ""
        lift = "".join(f' data-{k.lower()}="{esc(p[k])}"' for k in ("Shadow", "ShadowColour", "ShadowStyle", "GradientTo", "GradientDirection",
                                                                       "HoverBackground", "HoverForeground") if p.get(k))
        if p.get("GradientTo") or p.get("Shadow"):
            lift += f' data-gbase="{esc(p.get("Fill") or p.get("Background") or "")}"'
        attrs = f'id="{eid}" data-name="{esc(name)}" data-type="{ctype}"{tip}{styled}{lift}'
        kids = self.kids.get(cid, [])

        def inner(ptype, ref_size=None):
            return "".join(self.render(k, ptype, ref_size) for k in kids if self.by_id[k][2] not in ("ContextMenu", "Style"))

        if ctype == "Button":
            return f'<button {attrs} style="{";".join(css)}"{disabled}>{esc(p.get("Content", name))}</button>'
        if ctype == "TextBlock":
            wrap = "pre-wrap" if p.get("TextWrapping") == "Wrap" else "pre"            # (line breaks in the text are kept, as on the desktop)
            align = {"Center": "center", "Right": "right"}.get(p.get("TextAlignment"), "left")
            css += [f"white-space:{wrap}", f"text-align:{align}"]
            return f'<div {attrs} class="tb" style="{";".join(css)}">{esc(p.get("Text", ""))}</div>'
        if ctype == "TextBox":
            ph = esc(p.get("Watermark", ""))
            ro = " readonly" if str(p.get("IsReadOnly", "")).lower() == "true" else ""
            if str(p.get("AcceptsReturn", "")).lower() == "true":
                wrap = ' wrap="off"' if p.get("TextWrapping") == "NoWrap" else ""
                return f'<textarea {attrs}{wrap} placeholder="{ph}" style="{";".join(css)}"{ro}{disabled}>{esc(p.get("Text", ""))}</textarea>'
            kind = "password" if str(p.get("IsPassword", "")).lower() == "true" else "text"
            return f'<input type="{kind}" {attrs} value="{esc(p.get("Text", ""))}" placeholder="{ph}" style="{";".join(css)}"{ro}{disabled}>'
        if ctype == "CodeEditor":                               # (the desktop's code editor: a plain text area here)
            ro = " readonly" if str(p.get("IsReadOnly", "")).lower() == "true" else ""
            css += ["font-family:ui-monospace,Consolas,monospace", "white-space:pre", "tab-size:4"]
            return f'<textarea {attrs} wrap="off" spellcheck="false" style="{";".join(css)}"{ro}{disabled}>{esc(p.get("Text", ""))}</textarea>'
        if ctype == "RadioButton":
            checked = " checked" if str(p.get("IsChecked", "")).lower() == "true" else ""
            group = esc(f"{self.by_id[self.by_id[cid][1]][3] if self.by_id[cid][1] in self.by_id else 'form'}.{p.get('GroupName', '')}")
            return (f'<label {attrs} class="cb" style="{";".join(css)}"><input type="radio" name="{group}"{checked}{disabled}>'
                    f'<span>{esc(p.get("Content", ""))}</span></label>')
        if ctype == "Image":
            css.append(f"object-fit:{FIT.get(p.get('Stretch'), 'contain')}")
            src = self.picture(p.get("Source"))
            return f'<img {attrs} alt="" src="{esc(src)}" onerror="this.removeAttribute(\'src\')" style="{";".join(css)}">' if src else f'<img {attrs} alt="" style="{";".join(css)}">'
        if ctype == "DataGrid":
            cols = [c.strip() for c in str(p.get("Columns", "")).split(",") if c.strip()]
            rows = [[c.strip() for c in r.split("|")] for r in str(p.get("Items", "")).split(";") if r.strip()]
            return (f'<div {attrs} class="grid" tabindex="0" data-cols="{esc(json.dumps(cols))}" data-rows="{esc(json.dumps(rows))}" '
                    f'style="{";".join(css)}"></div>')
        if ctype == "TreeView":
            paths = [x.strip() for x in re.split(r"[,\n]", str(p.get("Items", ""))) if x.strip()]
            return f'<div {attrs} class="tree" tabindex="0" data-paths="{esc(json.dumps(paths))}" style="{";".join(css)}"></div>'
        if ctype in ("ColorPicker", "DatePicker", "TimePicker", "NumberBox"):          # the browser's own pickers (vml/pickers.py)
            kind = {"ColorPicker": "color", "DatePicker": "date", "TimePicker": "time", "NumberBox": "number"}[ctype]
            value = str(p.get("Value", ""))
            if ctype == "ColorPicker":
                value = (value if re.fullmatch(r"#[0-9A-Fa-f]{6}", value) else "#4F46E5").lower()
            elif ctype == "DatePicker" and not value:
                import datetime
                value = datetime.date.today().isoformat()
            extra = ""
            if ctype == "NumberBox":
                decimals = int(num(p.get("Decimals"), 0))
                step = p.get("Step") or (1 if decimals == 0 else 10 ** -decimals)
                extra = f' min="{esc(p.get("Minimum", "0"))}" max="{esc(p.get("Maximum", "100"))}" step="{esc(step)}"'
                value = value or str(p.get("Minimum", "0"))
            elif ctype == "DatePicker":
                extra = "".join(f' {a}="{esc(p[k])}"' for k, a in (("Minimum", "min"), ("Maximum", "max")) if p.get(k))
            return f'<input type="{kind}" {attrs} class="vpick" value="{esc(value)}"{extra} style="{";".join(css)}"{disabled}>'
        if ctype == "MarkdownView":                                 # Markdown, drawn by marked (vml/mdview.py)
            src = str(p.get("Source") or "").strip()
            return (f'<div {attrs} class="vmd" data-md="{esc(p.get("Text", ""))}" data-src="{esc(src)}" style="{";".join(css)}"></div>')
        if ctype == "MarkdownEditor":
            side = "" if str(p.get("ShowPreview", "true")).lower() not in ("false", "0", "no") else " nopv"
            return (f'<div {attrs} class="vmde{side}" style="{";".join(css)}"><textarea spellcheck="true"{disabled}>{esc(p.get("Text", ""))}</textarea>'
                    f'<div class="vmd"></div></div>')
        if ctype == "Calendar":
            import datetime
            value = str(p.get("Value") or "") or datetime.date.today().isoformat()
            rng = "".join(f' data-{a}="{esc(p[k])}"' for k, a in (("Minimum", "min"), ("Maximum", "max")) if p.get(k))
            return f'<div {attrs} class="vcal" data-value="{esc(value)}"{rng} style="{";".join(css)}"></div>'
        if ctype == "AutoCompleteBox":
            items = "".join(f'<option value="{esc(s.strip())}">' for s in str(p.get("Items", "")).split(",") if s.strip())
            return (f'<input type="text" {attrs} class="acb" list="dl_{eid}" value="{esc(p.get("Text", ""))}" placeholder="{esc(p.get("Watermark", ""))}" '
                    f'autocomplete="off" style="{";".join(css)}"{disabled}><datalist id="dl_{eid}">{items}</datalist>')
        if ctype == "HyperlinkButton":
            href = str(p.get("NavigateUri") or "").strip()
            link = f' href="{esc(href)}" target="_blank" rel="noopener"' if href else ' tabindex="0" role="button"'
            return f'<a {attrs} class="vlink"{link} style="{";".join(css)}">{esc(p.get("Content", name))}</a>'
        if ctype == "ToggleButton":
            on = "true" if str(p.get("IsChecked", "")).lower() == "true" else "false"
            return f'<button {attrs} class="tbtn" aria-pressed="{on}" style="{";".join(css)}"{disabled}>{esc(p.get("Content", name))}</button>'
        if ctype == "ToggleSwitch":
            checked = " checked" if str(p.get("IsChecked", "")).lower() == "true" else ""
            accent = f"--accent:{colour(p['Accent'])};" if p.get("Accent") else ""
            return (f'<label {attrs} class="cb tgl" style="{accent}{";".join(css)}"><input type="checkbox" role="switch"{checked}{disabled}>'
                    f'<i></i><span>{esc(p.get("Content", ""))}</span></label>')
        if ctype == "CheckBox":
            checked = " checked" if str(p.get("IsChecked", "")).lower() == "true" else ""
            return (f'<label {attrs} class="cb" style="{";".join(css)}"><input type="checkbox"{checked}{disabled}>'
                    f'<span>{esc(p.get("Content", ""))}</span></label>')
        if ctype in ("ComboBox", "ListBox"):
            items = [s.strip() for s in str(p.get("Items", "")).split(",") if s.strip()]
            sel = int(num(p.get("SelectedIndex"), -1))
            opts = "".join(f'<option{" selected" if i == sel else ""}>{esc(t)}</option>' for i, t in enumerate(items))
            size = ' size="6"' if ctype == "ListBox" else ""
            alt = ' class="alt"' if ctype == "ListBox" and str(p.get("AlternatingRows", "")).lower() == "true" else ""
            return f'<select {attrs}{size}{alt} style="{";".join(css)}"{disabled}>{opts}</select>'
        if ctype == "TabStrip":                                 # vml/tabs.py: tabs (top, bottom or down a side), the chosen page
            from .tabs import strip_geometry
            pages = [k for k in kids if self.by_id[k][2] == "TabPage"]
            sel = max(0, min(int(num(p.get("SelectedIndex"), 0)), len(pages) - 1)) if pages else 0
            heads = "".join(f'<button type="button"{" class=on" if i == sel else ""}'
                            f'{" style=display:none" if str(self.props.get(k, {}).get("IsVisible", "true")).lower() == "false" else ""}>'
                            f'{esc(self.props.get(k, {}).get("Header") or self.by_id[k][3])}</button>' for i, k in enumerate(pages))
            place, b, band, page = strip_geometry(p, num(p.get("Width"), 320), num(p.get("Height"), 220))
            at = lambda r: [f"left:{int(r[0] - b)}px", f"top:{int(r[1] - b)}px", f"width:{int(r[2])}px", f"height:{int(r[3])}px"]
            names = {self.by_id[k][3]: k for k in pages}
            shown = pages[sel] if pages else None
            same = str(self.props.get(shown, {}).get("SameAs") or "").strip() if shown else ""
            shown = names.get(same, shown)
            body = "".join(self.render(k, "TabStrip", (page[2], page[3]),
                                       ["position:absolute", *at(page)] + ([] if k == shown else ["display:none"]))
                           for k in pages)
            accent = colour(p.get("Accent") or "#4F46E5")
            css += ["box-sizing:border-box", "overflow:hidden"]
            from .tabs import upright
            turned = ' data-turned="1"' if upright(p) else ""
            if str(p.get("TabStyle") or "").lower() == "folder":
                turned += f' data-folder="1"'
                if p.get("Background"):
                    css.append(f"--page:{colour(p['Background'])}")
            return (f'<div {attrs} class="vtabs"{turned} data-sel="{sel}" data-place="{place.lower()}" style="--accent:{accent};{";".join(css)}">'
                    f'<div class="vtabh" style="{";".join(at(band))}">{heads}</div>{body}</div>')
        if ctype == "TabPage":
            same = f' data-same="{esc(str(p["SameAs"]).strip())}"' if str(p.get("SameAs") or "").strip() else ""
            return f'<div {attrs} class="vtabp"{same} style="{";".join(css)}">{inner("Frame", ref)}</div>'
        if ctype == "Toolbar":                                  # a row of buttons: "words=Handler", | for a divider
            from .tabs import toolbar_items
            out, i = [], 0
            for words, handler in toolbar_items(p.get("Items")):
                if words == "|":
                    out.append('<i class="sep"></i>')
                    continue
                out.append(f'<button type="button" data-i="{i}" data-run="{esc(handler)}">{esc(words)}</button>')
                i += 1
            return f'<div {attrs} class="vtool" style="{";".join(css)}">{"".join(out)}</div>'
        if ctype == "StatusBar":                                # vml/statusbar.py: panels split by |, {time} {date} kept current
            panels = [s.strip() for s in str(p.get("Panels") or "Ready").split("|")]
            if p.get("Text") not in (None, ""):
                panels[0] = str(p["Text"])
            spans = "".join(f'<span data-tpl="{esc(t)}">{esc(t)}</span>' for t in panels)
            return f'<div {attrs} class="sbar" style="{";".join(css)}">{spans}</div>'
        if ctype == "Timer":                                    # not seen: it ticks (see wire() in the page)
            on = "false" if str(p.get("IsEnabled", "true")).lower() == "false" else "true"
            return f'<span {attrs} data-interval="{int(num(p.get("Interval"), 1000))}" data-on="{on}" hidden></span>'
        if ctype == "ProgressBar":
            css = [c for c in css if not c.startswith(("background:", "color:"))]
            style = str(p.get("BarStyle") or "Solid").lower()
            flags = "".join(f' data-{k}="{v}"' for k, v in (
                ("value", num(p.get("Value"), 0)), ("min", num(p.get("Minimum"), 0)), ("max", num(p.get("Maximum"), 100)),
                ("style", style), ("text", str(p.get("ShowText", "")).lower() == "true"),
                ("busy", str(p.get("IsIndeterminate", "")).lower() == "true"),
                ("upright", str(p.get("Orientation", "")).lower() == "vertical")))
            css += [f"--track:{colour(p.get('Background') or '#E5E7EB')}", f"--bar:{colour(p.get('Foreground') or '#2563EB')}"]
            return f'<div {attrs} class="pbar"{flags} style="{";".join(css)}"><i></i><b></b></div>'
        if ctype == "Slider":
            css = [c for c in css if not c.startswith(("background:", "color:"))]
            low, high = int(num(p.get("Minimum"), 0)), int(num(p.get("Maximum"), 100))
            return (f'<input type="range" {attrs} class="slide" min="{low}" max="{max(low, high)}" '
                    f'value="{int(num(p.get("Value"), low))}" style="{";".join(css)}"{disabled}>')
        if ctype == "Rectangle":
            return f'<div {attrs} style="{";".join(css)}"></div>'
        if ctype == "Frame":
            ref_size = (num(p.get("Width")), num(p.get("Height"))) if p.get("Width") and p.get("Height") else None
            caption = f'<span class="cap">{esc(p.get("Text", ""))}</span>' if p.get("Text") else ""
            border = colour(p.get("BorderBrush") or "#9CA3AF")
            css += [f"border:1px solid {border}", "border-radius:4px"]
            return f'<div {attrs} class="frame" style="{";".join(css)}">{caption}{inner("Frame", ref_size)}</div>'
        if ctype == "Canvas":
            win = next((r for r in self.rows if r[2] == "Window"), None)
            wp = self.props.get(win[0], {}) if win else {}
            menu = any(r[2] == "TinyMenu" for r in self.rows)
            ref = (num(wp.get("Width"), 640), num(wp.get("Height"), 480) - (MENU_H if menu else 0))
            if parent_type in ("Canvas", "Frame"):          # a canvas in a canvas: it sits where it was put, at its own size
                ref = (num(p.get("Width"), ref[0]), num(p.get("Height"), ref[1]))
                css += ["overflow:hidden"]
            else:
                css += ["position:relative", "flex:1", "min-height:0", "overflow:hidden"]
            return f'<div {attrs} class="canvas" style="{";".join(css)}">{inner("Canvas", ref)}</div>'
        if ctype == "StackPanel":
            horiz = p.get("Orientation") == "Horizontal"
            css += ["display:flex", f"flex-direction:{'row' if horiz else 'column'}", f"gap:{int(num(p.get('Spacing')))}px"]
            return f'<div {attrs} style="{";".join(css)}">{inner("StackPanel")}</div>'
        if ctype == "Grid":
            def track(spec):
                out = []
                for d in str(spec or "*").split(","):
                    d = d.strip()
                    out.append(f"{num(d[:-1] or 1, 1):g}fr" if d.endswith("*") else ("auto" if d == "Auto" else f"{int(num(d))}px"))
                return " ".join(out)
            css += ["display:grid", f"grid-template-columns:{track(p.get('ColumnDefinitions'))}",
                    f"grid-template-rows:{track(p.get('RowDefinitions'))}"]
            cells = []
            for k in kids:
                kp = self.props.get(k, {})
                r, c = int(num(kp.get("Grid.Row"))) + 1, int(num(kp.get("Grid.Column"))) + 1
                rs, cs = max(1, int(num(kp.get("Grid.RowSpan"), 1))), max(1, int(num(kp.get("Grid.ColumnSpan"), 1)))
                cells.append(self.render(k, "Grid", None, [f"grid-row:{r} / span {rs}", f"grid-column:{c} / span {cs}", "min-width:0"]))
            return f'<div {attrs} style="{";".join(css)}">{"".join(cells)}</div>'
        if ctype == "DockPanel":
            last_fill = str(p.get("LastChildFill", "true")).lower() != "false"
            css += ["display:flex", "flex-direction:column"]
            return f'<div {attrs} style="{";".join(css)}">{self.dock(kids, last_fill)}</div>'
        if ctype == "Border":
            centre = any(self.props.get(k, {}).get("VerticalAlignment") == "Center" for k in kids)
            css += ["display:flex", "flex-direction:column"] + (["justify-content:center"] if centre else [])
            return f'<div {attrs} style="{";".join(css)}">{inner("Border")}</div>'
        if ctype == "ScrollViewer":
            css += ["overflow:auto"]
            return f'<div {attrs} style="{";".join(css)}">{inner("ScrollViewer")}</div>'
        if ctype == "TinyMenu":
            return self.menubar(eid, attrs, css, p)
        if ctype in ("MenuItem", "MenuTheme", "Script"):
            return ""
        return f'<div {attrs} style="{";".join(css)};border:1px dashed orange">[{esc(ctype)} {esc(name)}]</div>'

    def dock(self, kids, last_fill):
        """Avalonia's DockPanel, rebuilt: each child takes its edge of whatever space is left."""
        kids = [k for k in kids if self.by_id[k][2] not in ("ContextMenu", "MenuItem", "MenuTheme")]
        if not kids:
            return ""
        if len(kids) == 1 and last_fill:
            return f'<div style="flex:1;min-height:0;min-width:0;display:flex;flex-direction:column">{self.render(kids[0], "DockFill", None, ["flex:1", "min-height:0"])}</div>'
        first, rest = kids[0], self.dock(kids[1:], last_fill)
        side = self.props.get(first, {}).get("DockPanel.Dock", "Left")
        child = self.render(first, "Dock")
        remaining = f'<div style="flex:1;min-height:0;min-width:0;display:flex;flex-direction:column">{rest}</div>'
        direction = "column" if side in ("Top", "Bottom") else "row"
        order = (child + remaining) if side in ("Top", "Left") else (remaining + child)
        return f'<div style="flex:1;min-height:0;min-width:0;display:flex;flex-direction:{direction}">{order}</div>'

    # ------------------------------------------------------------------ menus

    def menu_items(self, parent_id, top=False):
        out = []
        for k in self.kids.get(parent_id, []):
            _, _, ctype, name = self.by_id[k]
            if ctype != "MenuItem":
                continue
            p = self.props.get(k, {})
            eid = css_id(name)
            self.names[name] = eid
            if str(p.get("IsSeparator", "")).lower() == "true":
                out.append('<div class="msep"></div>')
                continue
            text = esc(p.get("Text") or p.get("Header") or name)
            text = re.sub(r"&amp;(\w)", r"<u>\1</u>", text)
            sub = self.menu_items(k)
            if p.get("OnClick"):
                self.handlers.append((eid, "OnClick", p["OnClick"], name))
            disabled = " disabled" if str(p.get("IsEnabled", "true")).lower() == "false" else ""
            key = f'<span class="key">{esc(p.get("Shortcut", ""))}</span>' if p.get("Shortcut") and not top else ""
            cls = "mtop" if top else "mi"
            out.append(f'<div class="{cls}{" has" if sub else ""}" id="{eid}" data-name="{esc(name)}" data-type="MenuItem"'
                       f'{disabled}><span class="mt">{text}</span>{key}'
                       + (f'<div class="drop">{sub}</div>' if sub else "") + "</div>")
        return "".join(out)

    def menubar(self, eid, attrs, css, p):
        roots = [r for r in self.rows if r[2] == "MenuItem" and r[1] is None]
        items = "".join(self.menu_items_for(r[0]) for r in roots)
        hover = " hover" if str(p.get("OpenOnHover", "")).lower() == "true" else ""
        return f'<div {attrs} class="menubar{hover}" style="{";".join(css + [f"min-height:{MENU_H}px"])}">{items}</div>'

    def menu_items_for(self, cid):
        # a top-level item rendered as if it were the only child of an invisible parent
        self.kids.setdefault(f"__top{cid}", [cid])
        return self.menu_items(f"__top{cid}", top=True)

    def theme_css(self):
        theme = next((self.props[r[0]] for r in self.rows if r[2] == "MenuTheme"), {})
        if not theme:
            return ""
        bg, fg = colour(theme.get("Background", "#f3f4f6")), colour(theme.get("Foreground", "#111827"))
        hbg, hfg = colour(theme.get("HoverBackground", bg)), colour(theme.get("HoverForeground", fg))
        pbg, pb = colour(theme.get("PopupBackground", "#ffffff")), colour(theme.get("PopupBorder", "#c0c0c0"))
        return (f".menubar{{background:{bg};color:{fg}}} .mtop:hover,.mtop.open{{background:{hbg};color:{hfg}}}"
                f" .drop{{background:{pbg};border-color:{pb}}}")

    def context_menus(self):
        out = []
        for r in self.rows:
            if r[2] == "ContextMenu":
                out.append(f'<div class="ctx drop" id="{css_id(r[3])}" data-name="{esc(r[3])}">{self.menu_items(r[0])}</div>')
                self.names[r[3]] = css_id(r[3])
        return "".join(out)

    # ------------------------------------------------------------------ the page

    def carried(self):
        """The files the app carries with it (Carry= on the window: names beside the form, with commas between):
        too big to sit in a script, read when wanted with Carried. Only those that are there, by a plain name."""
        win = next((r for r in self.rows if r[2] == "Window"), None)
        names = [n.strip() for n in str(self.props.get(win[0], {}).get("Carry") or "").split(",")] if win else []
        return [n for n in names if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", n) and (self.base / n).is_file()]

    def write_carried(self, folder):
        """Each carried file, beside the page as carried/NAME.js: a script that hands the page the file's text (a
        page opened from a phone's own storage can load a script, and nothing else, from beside itself)."""
        for name in self.carried():
            text = (self.base / name).read_text(encoding="utf-8")
            (Path(folder) / "carried").mkdir(exist_ok=True)
            (Path(folder) / "carried" / (name + ".js")).write_text(
                "window.__vmlCarried(" + json.dumps(name) + "," + json.dumps(text).replace("</script", "<\\/script") + ");\n", encoding="utf-8")

    def build(self, offline=True):
        win = next((r for r in self.rows if r[2] == "Window"), None)
        if win is None:
            raise ValueError(f"{self.path.name} has no @Window")
        wp = self.props.get(win[0], {})
        self.names[win[3]] = "vml_window"
        body = "".join(self.render(k, "Window") for k in self.kids.get(win[0], [])
                       if self.by_id[k][2] not in ("ContextMenu", "MenuItem", "MenuTheme"))
        scripts = {n: {"interp": (i or "lua").split()[0].lower(), "code": c} for n, (i, c) in self.scripts.items()}
        dkjson = (LUA_DIR / "dkjson.lua").read_text(encoding="utf-8")
        self.with_data = self.uses_data()
        main = next(iter(self.project.databases), "") if self.project is not None else ""
        theme = next((self.props[r[0]] for r in self.rows if r[2] == "MenuTheme"), {})
        self.bar_colour = colour(theme.get("Background") or wp.get("Background") or "#ffffff")
        data = {"form": win[3], "names": self.names, "scripts": scripts, "carry": self.carried(), "onOpened": wp.get("OnOpened", ""),
                "onKeyDown": wp.get("OnKeyDown", ""), "onKeyUp": wp.get("OnKeyUp", ""),
                "design": [int(num(wp.get("Width"), 0)), int(num(wp.get("Height"), 0))],     # the size it was drawn at
                "fit": str(wp.get("PhoneFit") or "Fit"), "turn": str(wp.get("PhoneTurn") or "Any"), "webFit": str(wp.get("WebFit") or "Window"), "linkPass": self.link_pass(wp, scripts), "webAddress": str(wp.get("WebAddress") or ""),
                "modules": self.modules, "project": self.project_name, "sources": self.sources(),
                "data": self.with_data, "databases": self.databases() if self.with_data else {}, "mainDb": main,
                "sqljs": SQLJS, "named": list(self.project.databases) if self.project is not None else [],
                "handlers": [{"id": e, "event": ev, "handler": h, "name": n} for e, ev, h, n in self.handlers],
                "styles": self.styles, "appBar": self.app_bar(wp, win[3])}
        if data["appBar"] and "StatusBar" not in self.names and data["design"][1]:
            data["design"][1] += 24                          # the bar along the foot is extra: the form keeps its full height
        bg = colour(wp.get("Background", "#ffffff"))
        return TEMPLATE.replace("%%TITLE%%", esc(wp.get("Title", win[3]))).replace("%%BG%%", bg) \
            .replace("%%BODY%%", body + self.context_menus() + "".join(self.state_rules)).replace("%%THEME%%", self.theme_css()) \
            .replace("%%DATA%%", json.dumps(data).replace("</", "<\\/")) \
            .replace("%%DKJSON%%", json.dumps(dkjson).replace("</", "<\\/")).replace("%%WASMOON%%", WASMOON) \
            .replace("%%SOURCE%%", esc(self.path.name)).replace("%%BAR%%", self.bar_colour) \
            .replace("%%ACCENT%%", colour(wp.get("Accent") if str(wp.get("Accent") or "").lower() not in ("", "system") else "#4F46E5")) \
            .replace("%%APP%%", self.app_tags(wp)) \
            .replace("%%BUNDLE%%", (self.bundle() if offline else "") + (self.marked() if self.uses_markdown(wp) else ""))

    def app_bar(self, wp, name):
        """Terms · About · version along the foot (AppBar=true on the Window): see vml/appbar.py."""
        if str(wp.get("AppBar", "")).lower() not in ("true", "1", "yes"):
            return None
        from . import __version__
        return {"title": str(wp.get("Title") or name), "version": str(wp.get("Version") or ""),
                "terms": str(wp.get("Terms") or ""), "about": str(wp.get("About") or ""),
                "updateFrom": str(wp.get("UpdateFrom") or ""), "updateApk": str(wp.get("UpdateApk") or ""),
                "made": __version__}

    def bundle(self):
        """The Lua engine inside the page: no CDN, works offline and behind strict firewalls."""
        import base64
        js = (WEB_DIR / "wasmoon.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
        wasm = base64.b64encode((WEB_DIR / "glue.wasm").read_bytes()).decode()
        out = (f"<script>{js}</script>\n"
               f'<script>window.VML_WASM = "data:application/wasm;base64,{wasm}";</script>')
        if self.with_data:                                  # SQLite too, only for pages that use a database
            sql = (WEB_DIR / "sql-wasm.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
            sqlwasm = base64.b64encode((WEB_DIR / "sql-wasm.wasm").read_bytes()).decode()
            out += f'\n<script>{sql}</script>\n<script>window.VML_SQLWASM = "{sqlwasm}";</script>'
        return out


def export_html(vml_path, out_path=None, offline=True, project=None, base_dir=None):
    """offline=True (the default) puts the Lua engine inside the page (about 420 KB more); False loads it from a CDN.
    project: the form's project, when it can't be found from where the file is (its modules go in the page);
    base_dir: where the form's picture files are, if not beside vml_path."""
    made = Page(vml_path, project, base_dir)
    page = made.build(offline=offline)
    out = Path(out_path) if out_path else Path(vml_path).with_suffix(".html")
    out.write_text(page, encoding="utf-8")
    made.write_carried(out.parent)
    return str(out)


TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="%%BAR%%">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="application-name" content="%%TITLE%%">
%%APP%%<meta name="generator" content="VML (from %%SOURCE%%)">
<title>%%TITLE%%</title>
<style>
  html, body { margin: 0; height: 100%; touch-action: manipulation; -webkit-text-size-adjust: 100%; }
  body.phone { overflow-x: hidden; }
  /* the app's own accent (Accent= on the window): selections, ticks and the chosen row, not the device's colour */
  :root { --accent: %%ACCENT%%; }
  input, progress { accent-color: var(--accent); }
  select option:checked { background: var(--accent) linear-gradient(0deg, var(--accent), var(--accent)); color: #fff; }
  ::selection { background: var(--accent); color: #fff; }
  body { font: 13px system-ui, -apple-system, "Segoe UI", Ubuntu, sans-serif; color: #111827; background: %%BG%%; }
  #vml_window { position: absolute; inset: 0; display: flex; flex-direction: column; overflow: hidden; }
  /* on a screen with room to spare the form is shown as a window: its own size, in the middle, with an edge */
  body.framed { background: #E9ECF1; }
  body.framed #vml_window { background: %%BG%%; border-radius: 10px; box-shadow: 0 0 0 1px #C9CED6, 0 10px 34px rgba(17, 24, 39, .16), 0 2px 6px rgba(17, 24, 39, .08); }   /* (the edge is drawn outside it: the form keeps its exact size) */
  #vml_window > * { flex: 1; min-height: 0; }
  #vml_window > .menubar { flex: 0 0 auto; }
  button { font: inherit; padding: 4px 10px; border: 1px solid #c4c8cf; border-radius: 4px; background: #f7f7f8; cursor: pointer; }
  button:hover { border-color: #9ca3af; } button:active { background: #e5e7eb; }
  select.alt option:nth-child(even) { background: #E8EEEC; }
  * { scrollbar-width: thin; scrollbar-color: rgba(60,70,80,.32) transparent; }
  ::-webkit-scrollbar { width: 10px; height: 10px; } ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: rgba(60,70,80,.28); border-radius: 6px; border: 2px solid transparent; background-clip: padding-box; }
  ::-webkit-scrollbar-thumb:hover { background-color: rgba(60,70,80,.5); }
  select.alt option { padding: 3px 2px; }
  input[type=text], input[type=password], textarea, select { font: inherit; box-sizing: border-box; border: 1px solid #c4c8cf; border-radius: 3px; padding: 3px 5px; background: #fff; }
  .grid, .tree { box-sizing: border-box; border: 1px solid #c4c8cf; background: #fff; overflow: auto; outline: none; }
  .grid table { border-collapse: collapse; width: 100%; }
  .grid th { position: sticky; top: 0; background: #f3f4f6; text-align: left; font-weight: 600; border-bottom: 1px solid #c4c8cf; padding: 3px 8px; white-space: nowrap; }
  .grid td { padding: 3px 8px; border-bottom: 1px solid #eef0f3; white-space: nowrap; cursor: default; }
  .grid tr:nth-child(even) td { background: #fafafa; }
  .grid tr.sel td, .tree .ti.sel > span { background: #2563eb; color: #fff; }
  .tree { padding: 3px 0; }
  .tree .ti > span { display: block; padding: 2px 6px; white-space: nowrap; cursor: default; }
  .tree .kids { margin-left: 16px; }
  img[data-type=Image]:not([src]) { visibility: hidden; }
  textarea { resize: none; }
  .cb { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
  .tb { overflow: hidden; text-overflow: ellipsis; }
  .canvas > *, .frame > * { box-sizing: border-box; }
  .slide { margin: 0; padding: 0; accent-color: #2563EB; touch-action: none; }
  .vpick { box-sizing: border-box; font: inherit; }
  input[type=color].vpick { padding: 0 2px; cursor: pointer; }
  .tgl input { position: absolute; opacity: 0; width: 0; height: 0; }
  .tgl i { flex: 0 0 40px; height: 22px; border-radius: 11px; background: #D1D5DB; position: relative; transition: background .15s; cursor: pointer; }
  .tgl i::after { content: ""; position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: left .15s; }
  .tgl input:checked + i { background: var(--accent, #4F46E5); }
  .tgl input:checked + i::after { left: 21px; }
  .tgl input:disabled + i { opacity: .45; }
  .vmd { overflow: auto; background: #fff; color: #1F2937; font: 14px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; padding: 14px 20px; box-sizing: border-box; }
  .vmd > :first-child { margin-top: 0; }
  .vmd h1, .vmd h2 { border-bottom: 1px solid #E5E7EB; padding-bottom: .25em; }
  .vmd h1 { font-size: 1.75em; margin: .4em 0 .5em; } .vmd h2 { font-size: 1.4em; margin: 1.1em 0 .5em; } .vmd h3 { font-size: 1.15em; margin: 1em 0 .4em; }
  .vmd p, .vmd ul, .vmd ol, .vmd table, .vmd pre, .vmd blockquote { margin: 0 0 .8em; }
  .vmd a { color: #2563EB; text-decoration: none; } .vmd a:hover { text-decoration: underline; }
  .vmd code { background: #F3F4F6; border-radius: 4px; padding: .1em .35em; font: .92em ui-monospace, Consolas, monospace; }
  .vmd pre { background: #F3F4F6; border-radius: 8px; padding: 12px 14px; overflow: auto; }
  .vmd pre code { background: none; padding: 0; }
  .vmd table { border-collapse: collapse; } .vmd th, .vmd td { border: 1px solid #E5E7EB; padding: 6px 10px; text-align: left; vertical-align: top; }
  .vmd th { background: #F3F4F6; }
  .vmd blockquote { border-left: 3px solid #E5E7EB; padding: 0 0 0 12px; color: #6B7280; }
  .vmd img { max-width: 100%; }
  .vmde { display: flex; background: #fff; box-sizing: border-box; border: 1px solid #D1D5DB; }
  .vmde textarea { flex: 1 1 50%; border: none; border-right: 1px solid #E5E7EB; background: #FAFAFA; padding: 12px; font: 13px/1.5 ui-monospace, Consolas, monospace; outline: none; min-width: 0; }
  .vmde .vmd { flex: 1 1 50%; min-width: 0; }
  .vmde.nopv .vmd { display: none; } .vmde.nopv textarea { border-right: none; }
  #vml_mdbox { position: fixed; inset: 0; background: rgba(17,24,39,.35); display: flex; align-items: center; justify-content: center; z-index: 9999; }
  #vml_mdbox .box { width: min(860px, 94vw); height: min(720px, 90vh); background: #fff; border: 3px solid var(--edge); display: flex; flex-direction: column; box-shadow: 0 12px 40px rgba(0,0,0,.25); }
  #vml_mdbox .bar { background: var(--edge); color: var(--ink); display: flex; align-items: center; padding: 0 4px 0 12px; height: 30px; font: 600 13px system-ui, sans-serif; flex: none; }
  #vml_mdbox .bar span { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #vml_mdbox .bar button, #vml_mdbox .tools button { border: none; background: transparent; color: inherit; font-size: 15px; padding: 2px 8px; border-radius: 6px; cursor: pointer; }
  #vml_mdbox .bar button:hover, #vml_mdbox .tools button:hover { background: rgba(127,127,127,.25); }
  #vml_mdbox .tools { display: flex; gap: 4px; padding: 6px 10px; flex: none; color: #374151; }
  #vml_mdbox .tools button:disabled { color: #D1D5DB; cursor: default; background: none; }
  #vml_mdbox .tools .sp { flex: 1; }
  #vml_mdbox .main { flex: 1; min-height: 0; display: flex; }
  #vml_mdbox .main > * { flex: 1; height: auto; border: none; }
  #vml_mdbox .foot { display: flex; justify-content: flex-end; gap: 8px; padding: 8px 12px; flex: none; }
  #vml_mdbox .foot button { border: 1px solid #D1D5DB; background: #fff; border-radius: 8px; padding: 6px 16px; font: 13px system-ui, sans-serif; cursor: pointer; }
  #vml_mdbox .foot button.go { background: var(--edge); color: var(--ink); border-color: var(--edge); font-weight: 600; }
  .vcal { background: #fff; border: 1px solid #D1D5DB; border-radius: 10px; padding: 6px; box-sizing: border-box; font-size: 13px; user-select: none; }
  .vcal .hd { display: flex; align-items: center; justify-content: space-between; font-weight: 600; margin-bottom: 4px; }
  .vcal .hd b { cursor: pointer; padding: 2px 8px; border-radius: 6px; font-weight: 600; }
  .vcal .hd b:hover { background: #EEF2FF; }
  .vcal .gr { display: grid; grid-template-columns: repeat(7, 1fr); gap: 2px; text-align: center; }
  .vcal .gr i { font-style: normal; color: #6B7280; font-size: 11px; }
  .vcal .gr span { padding: 4px 0; border-radius: 6px; cursor: pointer; }
  .vcal .gr span:hover { background: #EEF2FF; }
  .vcal .gr span.on { background: #4F46E5; color: #fff; }
  .vcal .gr span.out { color: #D1D5DB; pointer-events: none; }
  .vlink { color: #2563EB; text-decoration: underline; cursor: pointer; }
  .vtabs { box-sizing: border-box; }
  .vtabh { position: absolute; display: flex; padding-left: 4px; box-sizing: border-box; border: 0 solid #E5E7EB; }
  .vtabs[data-place="top"] > .vtabh { border-bottom-width: 1px; }
  .vtabs[data-place="bottom"] > .vtabh { border-top-width: 1px; }
  .vtabs[data-place="left"] > .vtabh, .vtabs[data-place="right"] > .vtabh { flex-direction: column; padding: 6px 4px; gap: 2px; }
  .vtabs[data-place="left"] > .vtabh { border-right-width: 1px; }
  .vtabs[data-place="right"] > .vtabh { border-left-width: 1px; }
  .vtabh button { border: none; background: none; padding: 0 14px; color: #6B7280; font: inherit; cursor: pointer; position: relative; flex: none; }
  .vtabs[data-place="left"] > .vtabh button, .vtabs[data-place="right"] > .vtabh button { height: 34px; text-align: left; padding: 0 12px; border-radius: 6px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .vtabs[data-turned] > .vtabh { padding: 6px 0; align-items: stretch; }
  .vtabs[data-turned] > .vtabh button { height: auto !important; padding: 14px 0 !important; text-align: center !important; }
  .vtabs[data-turned][data-place="left"] > .vtabh button { writing-mode: sideways-lr; }
  .vtabs[data-turned][data-place="right"] > .vtabh button { writing-mode: vertical-rl; }
  .vtabh button.on { color: #111827; font-weight: 600; }
  .vtabs[data-folder] > .vtabh { gap: 2px; overflow: visible; z-index: 1; }
  .vtabs[data-folder] > .vtabh button { background: #EEF1F4; border: 1px solid #D1D5DB; overflow: hidden; }
  .vtabs[data-folder] > .vtabh button.on { background: var(--page, #fff) !important; }
  .vtabs[data-folder] > .vtabh button.on::after { border-radius: 0; }
  .vtabs[data-folder][data-place="top"] > .vtabh { align-items: flex-end; }
  .vtabs[data-folder][data-place="top"] > .vtabh button { border-bottom: none; border-radius: 7px 7px 0 0; height: 30px; }
  .vtabs[data-folder][data-place="top"] > .vtabh button.on { height: 34px; margin-bottom: -1px; }
  .vtabs[data-folder][data-place="top"] > .vtabh button.on::after { left: 0; right: 0; top: 0; bottom: auto; height: 3px; }
  .vtabs[data-folder][data-place="bottom"] > .vtabh { align-items: flex-start; }
  .vtabs[data-folder][data-place="bottom"] > .vtabh button { border-top: none; border-radius: 0 0 7px 7px; height: 30px; }
  .vtabs[data-folder][data-place="bottom"] > .vtabh button.on { height: 34px; margin-top: -1px; }
  .vtabs[data-folder][data-place="bottom"] > .vtabh button.on::after { left: 0; right: 0; bottom: 0; top: auto; height: 3px; }
  .vtabs[data-folder][data-place="left"] > .vtabh { padding-right: 0; align-items: flex-end; }
  .vtabs[data-folder][data-place="left"] > .vtabh button { border-right: none; border-radius: 7px 0 0 7px; width: calc(100% - 3px); }
  .vtabs[data-folder][data-place="left"] > .vtabh button.on { width: calc(100% + 1px); margin-right: -1px; }
  .vtabs[data-folder][data-place="left"] > .vtabh button.on::after { left: 0; top: 0; bottom: 0; width: 3px; }
  .vtabs[data-folder][data-place="right"] > .vtabh { padding-left: 0; align-items: flex-start; }
  .vtabs[data-folder][data-place="right"] > .vtabh button { border-left: none; border-radius: 0 7px 7px 0; width: calc(100% - 3px); }
  .vtabs[data-folder][data-place="right"] > .vtabh button.on { width: calc(100% + 1px); margin-left: -1px; }
  .vtabs[data-folder][data-place="right"] > .vtabh button.on::after { right: 0; top: 0; bottom: 0; width: 3px; }
  .vtabs[data-place="left"] > .vtabh button.on, .vtabs[data-place="right"] > .vtabh button.on { background: color-mix(in srgb, var(--accent) 11%, transparent); }
  .vtabh button.on::after { content: ""; position: absolute; background: var(--accent); border-radius: 2px; }
  .vtabs[data-place="top"] > .vtabh button.on::after { left: 6px; right: 6px; bottom: -1px; height: 3px; }
  .vtabs[data-place="bottom"] > .vtabh button.on::after { left: 6px; right: 6px; top: -1px; height: 3px; }
  .vtabs[data-place="left"] > .vtabh button.on::after { left: 0; top: 6px; bottom: 6px; width: 3px; }
  .vtabs[data-place="right"] > .vtabh button.on::after { right: 0; top: 6px; bottom: 6px; width: 3px; }
  .vtool { display: flex; align-items: center; gap: 2px; padding: 0 6px; background: #F9FAFB; border-bottom: 1px solid #E5E7EB; box-sizing: border-box; overflow: hidden; }
  .vtool button { border: 1px solid transparent; border-radius: 6px; padding: 3px 8px; background: transparent; font: inherit; cursor: pointer; white-space: nowrap; }
  .vtool button:hover { background: rgba(79,70,229,0.08); border-color: rgba(79,70,229,0.25); }
  .vtool .sep { width: 1px; height: 20px; background: #E5E7EB; margin: 0 4px; }
  .sbar { display: flex; align-items: center; background: #F3F4F6; color: #374151; border-top: 1px solid #D1D5DB; box-sizing: border-box; overflow: hidden; font-size: 12px; }
  .sbar span { padding: 0 10px; white-space: nowrap; border-left: 1px solid #D1D5DB; }
  .sbar span:first-child { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; border-left: none; }
  .vlink:hover { color: #1E40AF; }
  .tbtn[aria-pressed=true] { filter: brightness(.88); box-shadow: inset 0 2px 4px rgba(0,0,0,.18); }
  .pbar { position: absolute; overflow: hidden; display: flex; align-items: center; }
  .pbar::before { content: ""; position: absolute; inset: 0; background: var(--track); border-radius: 3px; }
  .pbar > i { position: absolute; left: 0; top: 0; bottom: 0; width: 0; background: var(--bar); border-radius: 3px; }
  .pbar > b { position: relative; width: 100%; text-align: center; font-weight: normal; font-size: 12px; color: #111827; }
  .pbar[data-style="thin"]::before, .pbar[data-style="thin"] > i { top: calc(50% - 2px); bottom: calc(50% - 2px); border-radius: 2px; }
  .pbar[data-style="blocks"] > i { background: repeating-linear-gradient(90deg, var(--bar) 0 var(--blk, 10px), transparent var(--blk, 10px) calc(var(--blk, 10px) + 2px)); border-radius: 0; }
  .pbar[data-upright="True"] > i { top: auto; right: 0; width: auto; height: 0; }
  .pbar[data-upright="True"][data-style="blocks"] > i { background: repeating-linear-gradient(0deg, var(--bar) 0 var(--blk, 10px), transparent var(--blk, 10px) calc(var(--blk, 10px) + 2px)); }
  .pbar[data-busy="True"] > i { width: 30%; animation: vmlbusy 1.6s ease-in-out infinite alternate; }
  @keyframes vmlbusy { from { left: 0; } to { left: 70%; } }
  .frame { position: absolute; }
  .frame > .cap { position: absolute; top: -0.7em; left: 8px; padding: 0 4px; background: inherit; background-color: %%BG%%; line-height: 1.2; }
  .menubar { display: flex; align-items: stretch; background: #f3f4f6; border-bottom: 1px solid #e5e7eb; user-select: none; position: relative; z-index: 10; }
  .mtop { position: relative; padding: 4px 10px; cursor: default; display: flex; align-items: center; }
  .mtop:hover, .mtop.open { background: #e5e7eb; }
  .drop { display: none; position: absolute; left: 0; top: 100%; min-width: 180px; background: #fff; color: #222; border: 1px solid #c0c0c0;
          box-shadow: 0 4px 14px rgba(0,0,0,.12); padding: 4px 0; z-index: 20; }
  .mtop.open > .drop, .menubar.hover .mtop:hover > .drop { display: block; }
  .mi { position: relative; display: flex; justify-content: space-between; gap: 24px; padding: 5px 22px; white-space: nowrap; cursor: default; }
  .mi:hover { background: #2563eb; color: #fff; }
  .mi.has::after { content: "\25B8"; }
  .mi.has > .drop { left: 100%; top: -5px; }
  .mi.has:hover > .drop { display: block; }
  .mi[disabled], .mtop[disabled] { color: #9ca3af; pointer-events: none; }
  .key { color: inherit; opacity: .6; }
  .msep { height: 1px; background: #ddd; margin: 4px 8px; }
  .ctx { position: fixed; }
  %%THEME%%
  #vml_appbar { flex: 0 0 24px !important; display: flex; align-items: center; justify-content: flex-end; gap: 6px; padding: 0 10px;
    font: 11px system-ui, -apple-system, "Segoe UI", sans-serif; color: #6B7280; border-top: 1px solid #E5E7EB; background: inherit; z-index: 5; }
  #vml_appbar.inbar { position: absolute; right: 0; top: 0; bottom: 0; border: 0; background: transparent; color: inherit; }
  #vml_appbar a { color: inherit; text-decoration: none; cursor: pointer; }
  #vml_appbar a:hover { text-decoration: underline; }
  #vml_appbar .hz { display: none; background: #FACC15; color: #422006; border-radius: 8px; padding: 1px 8px; font-weight: 600; }
  #vml_appbar .hz:hover { background: #EAB308; text-decoration: none; }
  #vml_appbar .hz.major { background: #DC2626; color: #fff; }
  #vml_appbar .hz.major:hover { background: #B91C1C; }
  #vml_status { position: fixed; right: 8px; bottom: 6px; font-size: 11px; color: #6b7280; opacity: .8; pointer-events: none; }
</style>
</head>
<body>
<div id="vml_window">%%BODY%%</div>
<div id="vml_status">loading Lua...</div>
%%BUNDLE%%
<script type="module">
// The VML runtime for the web: Lua 5.4 (WebAssembly) running the form's scripts against a JavaScript Vml().
const VML = %%DATA%%;
const DKJSON = %%DKJSON%%;
const settings = {};
// What a script saves with SetSetting is kept in the browser (or the phone app) for the next time the app is
// opened, as it is on the desktop. Each app has its own. What the engine itself notes (event_x and the like) isn't kept.
const SETTINGS_KEY = `vmlset:${VML.project || ""}:${VML.form}`;
let keptSettings = {};
try { keptSettings = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}") || {}; Object.assign(settings, keptSettings); } catch (err) { keptSettings = {}; }
function keepSetting(k, v) { keptSettings[k] = v; try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(keptSettings)); } catch (err) {} }
const status = document.getElementById("vml_status");
const el = name => {
  const s = String(name), dot = s.indexOf(".");
  const id = VML.names[dot > 0 && s.slice(0, dot) === VML.form ? s.slice(dot + 1) : s];
  return id ? document.getElementById(id) : null;
};
const textOf = e => e.matches("input,textarea") ? e.value : e.matches("label.cb") ? e.querySelector("span").textContent
  : e.matches("[data-type=MenuItem]") ? e.querySelector(".mt").textContent : e.textContent;
const setText = (e, v) => { if (e.matches("input,textarea")) e.value = v; else if (e.matches("label.cb")) e.querySelector("span").textContent = v;
  else if (e.matches("[data-type=MenuItem]")) e.querySelector(".mt").textContent = v.replace(/&/g, ""); else e.textContent = v; };
const truthy = v => ["true", "1", "yes"].includes(String(v).toLowerCase());
const sbarFill = t => { if (!t.includes("{")) return t; const d = new Date(), hm = d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }),
  dt = `${d.getDate()} ${d.toLocaleString("en-GB", { month: "short" })} ${d.getFullYear()}`;
  return t.replace(/\{datetime\}/g, `${dt} ${hm}`).replace(/\{date\}/g, dt).replace(/\{time\}/g, hm); };
const tabPick = (t, i) => {
  const heads = [...t.querySelectorAll(":scope > .vtabh > button")], pages = [...t.querySelectorAll(":scope > .vtabp")];
  if (!pages.length) return false;
  i = Math.max(0, Math.min(Number(i) || 0, pages.length - 1));
  const moved = String(i) !== t.dataset.sel;
  heads.forEach((h, k) => h.classList.toggle("on", k === i));
  const same = pages[i].dataset.same, shown = (same && pages.find(pg => pg.dataset.name === same)) || pages[i];
  pages.forEach(pg => pg.style.display = pg === shown ? "" : "none");
  t.dataset.sel = String(i);
  return moved;
};
const toolButtons = (t, items) => { let i = 0; t.innerHTML = String(items || "").split(",").map(s => s.trim()).filter(Boolean).map(s => {
  if (s === "|") return '<i class="sep"></i>';
  const [w, h = ""] = s.split("="), b = document.createElement("button");
  b.type = "button"; b.dataset.i = String(i++); b.dataset.run = h.trim(); b.textContent = w.trim(); return b.outerHTML; }).join(""); };
const sbarDraw = b => b.querySelectorAll("span").forEach(s => s.textContent = sbarFill(s.dataset.tpl || ""));
let lastPointer = { x: 40, y: 40 }, lua = null;
document.addEventListener("mousemove", e => lastPointer = { x: e.clientX, y: e.clientY }, true);

// grids and trees are built here, so the page and a script filling them later go the same way
const changed = e => e.dispatchEvent(new Event("change"));
function fillGrid(e, cols, rows) {
  const keep = gridValue(e);
  e._cols = cols.map(String); e._rows = rows.map(r => r.map(v => v == null ? "" : String(v)));
  const cell = (tag, t) => { const c = document.createElement(tag); c.textContent = t; return c; };
  const table = document.createElement("table"), head = table.createTHead().insertRow(), body = table.createTBody();
  e._cols.forEach(c => head.appendChild(cell("th", c)));
  e._rows.forEach((r, i) => { const tr = body.insertRow(); tr.dataset.i = i; e._cols.forEach((_, c) => tr.appendChild(cell("td", r[c] ?? ""))); });
  e.replaceChildren(table);
  e._sel = keep === "" ? -1 : e._rows.findIndex(r => r[0] === keep);
  markGrid(e);
  if (gridValue(e) !== keep) changed(e);
}
function markGrid(e) { e.querySelectorAll("tbody tr").forEach(tr => tr.classList.toggle("sel", Number(tr.dataset.i) === e._sel)); }
const gridValue = e => e._rows && e._sel >= 0 && e._rows[e._sel] ? (e._rows[e._sel][0] ?? "") : "";
const gridItem = e => e._rows && e._sel >= 0 && e._rows[e._sel] ? JSON.stringify(Object.fromEntries(e._cols.map((c, i) => [c, e._rows[e._sel][i] ?? ""]))) : "";
function rowsFrom(json) {
  const text = String(json ?? "");
  if (!/^\s*[\[{]/.test(text)) return [["Item"], text.split("\n").filter(l => l.trim()).map(l => [l])];   // one item per line
  let data = []; try { data = JSON.parse(text); } catch { data = []; }
  if (!Array.isArray(data)) data = Object.values(data || {});
  if (data.length && data.every(d => d && typeof d === "object" && !Array.isArray(d))) { const cols = Object.keys(data[0]); return [cols, data.map(d => cols.map(c => d[c]))]; }
  if (data.length && data.every(Array.isArray)) return [data[0].map((_, i) => "Column" + (i + 1)), data];
  return [["Item"], data.map(d => [d])];
}
function fillTree(e, paths) {
  const keep = e._path || "";
  const made = new Map(); e.replaceChildren(); e._path = "";
  for (const path of paths) {
    const parts = String(path).split("/").map(s => s.trim()).filter(Boolean);
    parts.forEach((part, d) => {
      const key = parts.slice(0, d + 1).join("/");
      if (made.has(key)) return;
      const item = document.createElement("div"); item.className = "ti"; item.dataset.path = key;
      const label = document.createElement("span"); label.textContent = part; item.appendChild(label);
      const kids = document.createElement("div"); kids.className = "kids"; item.appendChild(kids);
      (d ? made.get(parts.slice(0, d).join("/")).querySelector(":scope > .kids") : e).appendChild(item);
      made.set(key, item);
    });
  }
  if (made.has(keep)) pickTree(e, keep);
  if ((e._path || "") !== keep) changed(e);
}
function fillSelect(e, items) {
  const keep = e.selectedIndex >= 0 ? e.options[e.selectedIndex].text : "";
  e.replaceChildren(...items.map(t => new Option(t)));
  const i = items.indexOf(keep), list = e.dataset.type === "ListBox";
  e.selectedIndex = keep !== "" && i >= 0 ? i : (list || !items.length ? -1 : 0);
  if ((e.selectedIndex >= 0 ? e.options[e.selectedIndex].text : "") !== keep) changed(e);
}
function pickTree(e, path) {
  e._path = ""; e.querySelectorAll(".ti.sel").forEach(t => t.classList.remove("sel"));
  const item = [...e.querySelectorAll(".ti")].find(t => t.dataset.path === path);
  if (item) { item.classList.add("sel"); e._path = path; }
}
document.querySelectorAll(".grid").forEach(e => {
  fillGrid(e, JSON.parse(e.dataset.cols), JSON.parse(e.dataset.rows));
  if (!e._cols.length && e._rows.length) fillGrid(e, e._rows[0].map((_, i) => "Column" + (i + 1)), e._rows);
  e.addEventListener("click", ev => { const tr = ev.target.closest("tbody tr"); if (!tr) return; const i = Number(tr.dataset.i); if (i !== e._sel) { e._sel = i; markGrid(e); changed(e); } });
});
document.querySelectorAll(".tree").forEach(e => {
  fillTree(e, JSON.parse(e.dataset.paths));
  e.addEventListener("click", ev => { const t = ev.target.closest(".ti"); if (!t || t.dataset.path === e._path) return; pickTree(e, t.dataset.path); changed(e); });
});

// ---- databases inside the page (SQLite compiled to WebAssembly): the same Db commands and ItemsSource as on the desktop.
// A project's SQLite files travel in the page. Changes are kept in this browser (localStorage), so they survive a
// reload and are shared by the app's other pages; they never go back into the file the page was made from.
let SQL = null, dbError = "";
const dbs = {}, dbSeen = {}, OWN_DB = "\u0000own";
const b64bytes = t => Uint8Array.from(atob(t), c => c.charCodeAt(0));
const bytesB64 = u => { let t = ""; for (let i = 0; i < u.length; i += 0x8000) t += String.fromCharCode.apply(null, u.subarray(i, i + 0x8000)); return btoa(t); };
const storeKey = name => VML.databases[name] ? `vmldb:${VML.project}:${name}:${VML.databases[name].hash}` : null;
function openStored(name) {
  const key = storeKey(name); let bytes = null;
  try { const saved = localStorage.getItem(key); if (saved) { bytes = b64bytes(saved); dbSeen[name] = localStorage.getItem(key + ":t") || ""; } } catch {}
  if (!bytes && VML.databases[name].data) bytes = b64bytes(VML.databases[name].data);
  return bytes ? new SQL.Database(bytes) : new SQL.Database();
}
function persist(name) {
  const key = storeKey(name); if (!key || !dbs[name]) return;
  try { const t = bytesB64(dbs[name].export()); if (t.length > 4e6) return; localStorage.setItem(key, t); dbSeen[name] = String(Date.now()); localStorage.setItem(key + ":t", dbSeen[name]); } catch {}
}
const dbName = name => name || VML.mainDb || OWN_DB;
function db(name) {
  name = dbName(name);
  if (!SQL) throw new Error("the database engine didn't load in this page");
  if (!dbs[name]) {
    if (VML.databases[name]) dbs[name] = openStored(name);
    else if (name === OWN_DB) { dbs[name] = new SQL.Database(); dbs[name].run("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)"); for (const [k, v] of Object.entries(settings)) dbs[name].run("INSERT OR REPLACE INTO settings VALUES (?, ?)", [k, v]); }
    else if ((VML.named || []).includes(name)) throw new Error(`the database '${name}' isn't inside this page (only SQLite files up to 16 MB travel with a page)`);
    else throw new Error(`no database called '${name}' is open (DbOpen it first, or name it in the project)`);
  }
  return dbs[name];
}
function query(name, sql, params = []) {
  const st = db(name).prepare(sql);
  try {
    st.bind(params);
    const cols = st.getColumnNames(), rows = [];
    while (st.step()) rows.push(st.get().map(v => v instanceof Uint8Array ? `(${v.length} bytes)` : v));
    return [cols, rows];
  } finally { st.free(); }
}
const REF = /\{\s*([A-Za-z_]\w*)(?:\.([A-Za-z_][\w.]*))?\s*\}/g;
const OWN_VALUE = { ComboBox: "SelectedItem", ListBox: "SelectedItem", TreeView: "SelectedItem", DataGrid: "SelectedValue", CheckBox: "IsChecked", RadioButton: "IsChecked", Button: "Content" };
const valueOf = (name, prop) => commands.GetProperty(name, prop || OWN_VALUE[el(name)?.dataset.type] || "Text");
function plan(src) {
  const m = /^\s*([A-Za-z_]\w*)\s*(?:\((.*)\))?\s*$/.exec(src.src);
  if (m && (VML.scripts[m[1]] || luaFunction(m[1]))) return ["script", m[1], (m[2] || "").split(",").map(a => a.trim().replace(/^['"]|['"]$/g, "")).filter(Boolean).map(a => [a, ""])];
  const refs = [];
  return ["sql", src.src.replace(REF, (_, n, p) => { refs.push([n, p || ""]); return "?"; }), refs];
}
let filling = 0;
const watched = new Set();
function fill(src) {
  const e = el(src.name);
  if (!e || filling > 20 || !String(src.src || "").trim()) return;
  const [kind, text, refs] = plan(src);
  const values = refs.map(([n, p]) => { if (!el(n)) return kind === "script" ? n : ""; watch(n); return valueOf(n, p); });
  filling++;
  try {
    let cols = [], rows = [];
    if (kind === "script") [cols, rows] = rowsFrom(run(text, values));
    else try { [cols, rows] = query(src.db, text, values); dbError = ""; } catch (err) { dbError = String(err.message || err); console.warn(`${src.name}.ItemsSource: ${dbError}`); }
    const first = rows.filter(r => r.length).map(r => r[0] == null ? "" : String(r[0]));
    if (e.matches(".grid")) { const own = JSON.parse(e.dataset.cols); fillGrid(e, own.length && own.length === cols.length ? own : cols, rows); }
    else if (e.matches(".tree")) fillTree(e, first);
    else if (e.matches("select")) fillSelect(e, first);
  } finally { filling--; }
}
function watch(n) {
  if (watched.has(n)) return;
  watched.add(n);
  const outer = el(n), t = outer.matches("label.cb") ? outer.querySelector("input") : outer;
  const again = () => dependents(n);
  if (outer.matches("input[type=text],input[type=password],textarea")) { let timer; t.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(again, 250); }); }
  else t.addEventListener("change", again);
}
function dependents(n) { for (const src of VML.sources) if (plan(src)[2].some(r => r[0] === n)) fill(src); }
function refill(test = () => true) { for (const src of VML.sources) if (test(src)) fill(src); }
window.addEventListener("focus", () => {              // another page of the app may have changed the data
  for (const name of Object.keys(dbs)) {
    const key = storeKey(name); if (!key) continue;
    let t = ""; try { t = localStorage.getItem(key + ":t") || ""; } catch {}
    if (t && t !== (dbSeen[name] || "")) { dbs[name] = openStored(name); refill(src => dbName(src.db) === name); }
  }
});

/* ---- Head mouse: hands-free, in-app control. Reuses the Mia tracker. Lazy: nothing loads until HeadMouse "on". ---- */
const HM_SEL = 'button,[role="button"],a[href],input:not([type=hidden]),select,textarea,[data-type="Button"],[data-type="MenuItem"],[data-type="CheckBox"],[data-type="RadioButton"],[data-type="ToggleSwitch"],.ti,tbody tr';
let hm = null;
function hmCtl() {
  if (hm) return hm;
  hm = { on:false, mode:"dwell", speed:30, speedY:0, dwell:1100, snapReach:0, snapPull:0, raf:0, video:null, land:null,
    centre:{x:0.5,y:0.42}, centreScale:0, cur:{x:0.5,y:0.5}, pending:false,
    hoverEl:null, hoverStart:0, cooldownUntil:0, blinkStart:0, blinkFired:false,
    gain(v){ return Math.max(1, 100/Math.max(2,Math.min(100, v || this.speed))); } };   // (v: up and down, when it has a speed of its own)
  const st = document.createElement("style");
  st.textContent = ".hm-hot{outline:3px solid var(--accent,#4F46E5)!important;outline-offset:-2px}.hm-fire{filter:brightness(1.35)}";
  document.head.appendChild(st);
  const c = document.createElement("div"); c.id = "vml_hmcursor";
  c.style.cssText = "position:fixed;z-index:2147483000;width:44px;height:44px;margin:-22px 0 0 -22px;border-radius:50%;border:3px solid var(--accent,#4F46E5);box-shadow:0 0 0 2px #fff,0 2px 8px rgba(0,0,0,.4);pointer-events:none;left:50%;top:50%;display:none";
  document.body.appendChild(c); hm.cursor = c;
  return hm;
}
function hmTargetAt(px, py) {
  const el = document.elementFromPoint(px, py); if (!el) return null;
  const t = el.closest(HM_SEL); const win = document.getElementById("vml_window");
  return (t && win && win.contains(t)) ? t : null;
}
function hmFire(el) { const h = hmCtl(), now = performance.now(); if (!el || now < h.cooldownUntil) return;
  h.cooldownUntil = now + 750;
  for (const type of ["pointerdown","mousedown","mouseup","click"])
    el.dispatchEvent(new MouseEvent(type, { bubbles:true, cancelable:true, view:window }));
  el.classList.add("hm-fire"); setTimeout(() => el.classList.remove("hm-fire"), 180);
}
async function hmStart() { const h = hmCtl(); if (h.on) return; h.on = true;
  try {
    if (window.__HM_FAKE) { h.land = window.__HM_FAKE; h.video = { currentTime:0 }; }
    else {
      const { FaceLandmarker, FilesetResolver } = await import("https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14");
      const fs = await FilesetResolver.forVisionTasks("https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/wasm");
      h.land = await FaceLandmarker.createFromOptions(fs, { baseOptions:{ modelAssetPath:"https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task" }, runningMode:"VIDEO", numFaces:1, outputFaceBlendshapes:true });
      const stream = await navigator.mediaDevices.getUserMedia({ video:{ facingMode:"user" } });
      h.video = document.createElement("video"); h.video.srcObject = stream; h.video.muted = true; h.video.playsInline = true; await h.video.play();
    }
    h.cursor.style.display = "block"; h.pending = true; h.raf = requestAnimationFrame(hmLoop);
  } catch (e) { console.warn("HeadMouse:", (e && e.message) || e); h.on = false; }
}
function hmStop() { const h = hmCtl(); h.on = false; cancelAnimationFrame(h.raf);
  if (h.cursor) h.cursor.style.display = "none";
  if (h.video && h.video.srcObject) h.video.srcObject.getTracks().forEach(t => t.stop());
  if (h.hoverEl) { h.hoverEl.classList.remove("hm-hot"); h.hoverEl = null; } }
function hmLoop() { const h = hmCtl(); if (!h.on) return;
  let res = null; try { res = h.land.detectForVideo(h.video, performance.now()); } catch (e) {}
  if (res && res.faceLandmarks && res.faceLandmarks[0]) {
    const lm = res.faceLandmarks[0], nose = lm[1], nx = 1 - nose.x, ny = nose.y;
    const top = lm[10], chin = lm[152], d = Math.hypot(top.x - chin.x, top.y - chin.y) || 0.33;
    if (!h.centreScale) h.centreScale = d;
    if (h.pending) { h.centreScale = d; h.centre = { x:nx, y:ny }; h.pending = false; }
    let f = h.centreScale / d; f = Math.min(3, Math.max(0.4, f)); const g = h.gain(), gy = h.gain(h.speedY);
    const tx = Math.min(1, Math.max(0, 0.5 + (nx - h.centre.x) * g * f)), ty = Math.min(1, Math.max(0, 0.5 + (ny - h.centre.y) * gy * f));
    h.cur.x += (tx - h.cur.x) * 0.35; h.cur.y += (ty - h.cur.y) * 0.35;
    const px = h.cur.x * innerWidth, py = h.cur.y * innerHeight;
    let el = hmTargetAt(px, py), sx = px, sy = py;
    if (h.snapReach > 0) {                               // snap: a control near enough counts as pointed at, and draws the ring in
      const reach = h.snapReach / 100 * innerWidth, win = document.getElementById("vml_window");
      const far = c => { const r = c.getBoundingClientRect(); return Math.hypot(Math.max(r.left - px, 0, px - r.right), Math.max(r.top - py, 0, py - r.bottom)); };
      if (!el && win) {
        if (h.hoverEl && h.hoverEl.isConnected && h.hoverEl.offsetParent && far(h.hoverEl) <= reach) el = h.hoverEl;   // (it keeps the one it has, while that is in reach)
        else { let best = reach; for (const c of win.querySelectorAll(HM_SEL)) { if (!c.offsetParent) continue; const d = far(c); if (d <= best) { best = d; el = c; } } }
      }
      if (el && h.snapPull > 0) { const r = el.getBoundingClientRect(), k = h.snapPull / 100; sx = px + (r.left + r.width / 2 - px) * k; sy = py + (r.top + r.height / 2 - py) * k; }
    }
    h.cursor.style.left = sx + "px"; h.cursor.style.top = sy + "px";
    if (el !== h.hoverEl) { if (h.hoverEl) h.hoverEl.classList.remove("hm-hot"); h.hoverEl = el; h.hoverStart = performance.now(); if (el) el.classList.add("hm-hot"); }
    const cats = (res.faceBlendshapes && res.faceBlendshapes[0]) ? res.faceBlendshapes[0].categories : [];
    const bs = {}; for (const c of cats) bs[c.categoryName] = c.score;
    if (h.mode === "blink") { const b = Math.max(bs.eyeBlinkLeft || 0, bs.eyeBlinkRight || 0);
      if (b > 0.6) { if (!h.blinkStart) h.blinkStart = performance.now(); else if (!h.blinkFired && performance.now() - h.blinkStart >= 300 && h.hoverEl) { hmFire(h.hoverEl); h.blinkFired = true; } }
      else if (b < 0.3) { h.blinkStart = 0; h.blinkFired = false; } }
    else if (h.mode === "mouth") { const m = bs.jawOpen || 0;
      if (m > 0.5) { if (!h.blinkStart) h.blinkStart = performance.now(); else if (!h.blinkFired && performance.now() - h.blinkStart >= 200 && h.hoverEl) { hmFire(h.hoverEl); h.blinkFired = true; } }
      else if (m < 0.25) { h.blinkStart = 0; h.blinkFired = false; } }
    else if (h.mode === "point") h.cursor.style.background = "none";   // the ring follows, and chooses nothing (for setting it up)
    else { const dwellMs = h.dwell || 1100;  // dwell (default; also the fallback for modes a build doesn't do yet)
      if (h.hoverEl) { const held = performance.now() - h.hoverStart;
        h.cursor.style.background = "conic-gradient(var(--accent,#4F46E5) " + Math.min(360, held / dwellMs * 360) + "deg,transparent 0deg)";
        if (held >= dwellMs) { const el = h.hoverEl; h.cursor.style.background = "none"; hmFire(el); h.hoverStart = performance.now() + 500; } }
      else h.cursor.style.background = "none"; }
  }
  h.raf = requestAnimationFrame(hmLoop);
}

const commands = {
  HeadMouse(on = "true") { if (/^(1|true|yes|on)$/i.test(String(on))) hmStart(); else hmStop(); return ""; },
  HeadMouseMode(mode = "dwell") { const h = hmCtl(); h.mode = String(mode).toLowerCase(); h.blinkStart = 0; h.blinkFired = false; return ""; },
  HeadMouseSpeed(percent = "30", vertical = "") { const h = hmCtl(); const n = parseInt(percent, 10), v = parseInt(vertical, 10);
    if (!isNaN(n)) h.speed = Math.max(2, Math.min(100, n));
    h.speedY = isNaN(v) ? 0 : Math.max(2, Math.min(100, v)); return ""; },
  // HeadMouseSnap(reach, pull): snap to controls. reach: how far outside a control the head can point and still be
  // taken as on it, as a percentage of the screen's width (0, the default: no snap). pull: how far the ring is drawn
  // from where the head points to that control's middle, 0 (not at all) to 100 (all the way).
  HeadMouseSnap(reach = "0", pull = "0") { const h = hmCtl(), r = parseFloat(reach), p = parseFloat(pull);
    h.snapReach = isNaN(r) ? 0 : Math.max(0, Math.min(50, r)); h.snapPull = isNaN(p) ? 0 : Math.max(0, Math.min(100, p)); return ""; },
  // HeadMouseClick(): choose whatever the head is pointing at now, as if it had been rested on: for a switch, a
  // sound or a touch to do the choosing while the head only points (HeadMouseMode "point"). "1" if there was something.
  HeadMouseClick() { const h = hmCtl(); if (!h.on || !h.hoverEl) return ""; const el = h.hoverEl; setTimeout(() => hmFire(el), 0); return "1"; },
  HeadMouseDwell(ms = "1100") { const n = parseInt(ms, 10); if (!isNaN(n)) hmCtl().dwell = Math.max(300, Math.min(10000, n)); return ""; },
  Recentre() { hmCtl().pending = true; return ""; },
  OnScreenKeyboard(on = "true") { console.info("OnScreenKeyboard: head-mouse selects controls now; the on-screen keyboard is a later build."); return ""; },
  DbOpen(name, connection) {
    try {
      const m = /^\s*sqlite\s*:(.*)$/i.exec(connection), target = (m ? m[1] : connection).trim();
      if (/^\s*odbc\s*:/i.test(connection) || (!m && target.includes("="))) throw new Error("ODBC isn't available in a web page: use a SQLite database, which travels inside the page");
      if (!SQL) throw new Error("the database engine didn't load in this page");
      const file = target.split(/[\\/]/).pop(), inside = Object.keys(VML.databases).find(n => VML.databases[n].file === file);
      if (inside === name) { delete dbs[name]; db(name); }
      else if (inside) dbs[name] = new SQL.Database(b64bytes(VML.databases[inside].data));
      else { dbs[name] = new SQL.Database(); if (target !== ":memory:") console.info(`${file} isn't inside this page, so the database '${name}' starts empty here`); }
      dbError = "";
      refill(src => dbName(src.db) === name);
      return "true";
    } catch (err) { dbError = String(err.message || err); console.warn("DbOpen", name, dbError); return ""; }
  },
  DbClose(name) { const had = !!dbs[name]; delete dbs[name]; return had ? "true" : "false"; },
  DbQuery(name, sql, ...params) {
    try { const [cols, rows] = query(name, sql, params); dbError = ""; return JSON.stringify(rows.map(r => Object.fromEntries(cols.map((c, i) => [c, r[i]])))); }
    catch (err) { dbError = String(err.message || err); console.warn("DbQuery", dbError); return "[]"; }
  },
  DbExecute(name, sql, ...params) {
    try { const d = db(name); d.run(sql, params); const n = d.getRowsModified(); dbError = ""; persist(dbName(name)); return String(n); }
    catch (err) { dbError = String(err.message || err); console.warn("DbExecute", dbError); return ""; }
  },
  DbError: () => dbError,
  DbTables(name = "") { try { return JSON.stringify(query(name, "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name")[1].map(r => r[0])); } catch { return "[]"; } },
  DbList: () => JSON.stringify([...new Set([...Object.keys(VML.databases), ...Object.keys(dbs).filter(n => n !== OWN_DB)])].map(n => ({ name: n, open: !!dbs[n], kind: dbs[n] ? "sqlite" : "" }))),
  DbDrivers: () => "[]",
  SqlQuery(sql, ...params) { try { const [cols, rows] = query(OWN_DB, sql, params); return JSON.stringify(rows.map(r => Object.fromEntries(cols.map((c, i) => [c, r[i]])))); } catch (err) { console.warn("SqlQuery", err); return "[]"; } },
  SqlExecute(sql, ...params) { try { const d = db(OWN_DB); d.run(sql, params); return String(d.getRowsModified()); } catch (err) { console.warn("SqlExecute", err); return ""; } },
  Requery(control = "") { refill(control ? src => src.name === control : undefined); return "true"; },
  SetProperty(name, prop, value = "") {
    const e = name === VML.form ? null : el(name);
    if (name === VML.form || !e) { if (prop === "Title") document.title = value; return ""; }
    const css = { Background: "background", Foreground: "color", Fill: "background" };
    if ((prop === "Background" || prop === "Fill") && e.dataset.shadow) {        // a 3D edge or a glow takes its colour from it
      e.dataset.gbase = value; e.style.boxShadow = shadowCss(e.dataset.shadow, e.dataset.shadowcolour, e.dataset.shadowstyle, value) || "none";
    }
    if (e.matches(".vmd") && (prop === "Text" || prop === "Source")) {
      if (prop === "Source" && String(value).trim()) e._go ? e._go(mdSource(value)) : mdLoad(e, mdSource(value));
      else if (prop === "Text") { e.dataset.md = value; if (!e.dataset.src) mdDraw(e, String(value).replace(/\\n/g, "\n")); }
      return "";
    }
    if (e.matches(".vtabs") && prop === "SelectedIndex") { tabPick(e, value); return ""; }
    if (e.matches(".vtabp") && prop === "Header") {
      const strip = e.parentNode, k = [...strip.querySelectorAll(":scope > .vtabp")].indexOf(e), h = strip.querySelectorAll(":scope > .vtabh > button")[k];
      if (h) h.textContent = String(value);
      return "";
    }
    if (e.matches(".vtool") && prop === "Items") { toolButtons(e, value); return ""; }
    if (e.matches(".sbar") && (prop === "Text" || prop === "Panels")) {
      if (prop === "Text") { const s = e.querySelector("span"); if (s) { s.dataset.tpl = String(value); s.textContent = sbarFill(String(value)); } }
      else e.innerHTML = String(value || "Ready").split("|").map(t => `<span data-tpl="${t.trim().replace(/"/g, "&quot;")}"></span>`).join(""), sbarDraw(e);
      return "";
    }
    if (e.matches(".vmde") && (prop === "Text" || prop === "ShowPreview")) {
      if (prop === "Text") { const ta = e.querySelector("textarea"); ta.value = String(value); mdDraw(e.querySelector(".vmd"), ta.value); }
      else e.classList.toggle("nopv", !truthy(value));
      return "";
    }
    if (e.dataset.type === "Timer" && (prop === "Interval" || prop === "IsEnabled")) {
      if (prop === "Interval") e.dataset.interval = String(Number(value) || 1000); else e.dataset.on = truthy(value) ? "true" : "false";
      setTimer(e);
    }
    else if (e.matches(".pbar") && (BAR_PROPS[prop] || prop === "Foreground" || prop === "Background")) {
      if (prop === "Foreground") e.style.setProperty("--bar", value);
      else if (prop === "Background") e.style.setProperty("--track", value);
      else if (prop === "BarStyle") e.dataset.style = String(value).toLowerCase();
      else if (prop === "Orientation") e.dataset.upright = String(value).toLowerCase() === "vertical" ? "True" : "False";
      else if (prop === "ShowText" || prop === "IsIndeterminate") e.dataset[BAR_PROPS[prop]] = truthy(value) ? "True" : "False";
      else e.dataset[BAR_PROPS[prop]] = String(Number(value) || 0);
      drawBar(e);
    }
    else if (e.matches(".slide") && ["Value", "Minimum", "Maximum"].includes(prop)) e[{ Value: "value", Minimum: "min", Maximum: "max" }[prop]] = String(Math.round(Number(value) || 0));
    else if (e.matches(".vpick") && ["Value", "Minimum", "Maximum", "Step"].includes(prop)) e[{ Value: "value", Minimum: "min", Maximum: "max", Step: "step" }[prop]] = e.type === "color" ? String(value).toLowerCase() : String(value);
    else if (e.matches(".tgl") && prop === "Accent") e.style.setProperty("--accent", value);
    else if (e.matches(".vcal") && ["Value", "Minimum", "Maximum"].includes(prop)) { e.dataset[{ Value: "value", Minimum: "min", Maximum: "max" }[prop]] = value; e._month = null; drawCal(e); }
    else if (e.matches(".acb") && prop === "Items") { const dl = document.getElementById("dl_" + e.id); if (dl) dl.innerHTML = String(value).split(",").map(s => s.trim()).filter(Boolean).map(s => `<option value="${s.replace(/"/g, "&quot;")}">`).join(""); }
    else if (e.matches(".vlink") && prop === "NavigateUri") { if (value) { e.href = value; e.target = "_blank"; } else e.removeAttribute("href"); }
    else if (e.matches(".tbtn") && prop === "IsChecked") e.setAttribute("aria-pressed", truthy(value) ? "true" : "false");
    else if (prop === "Class" || prop === "Style") restyle(e, prop, value);
    else if (prop === "Shadow" || prop === "ShadowColour" || prop === "ShadowStyle") { e.dataset[prop.toLowerCase()] = value; e.style.boxShadow = shadowCss(e.dataset.shadow, e.dataset.shadowcolour, e.dataset.shadowstyle, e.dataset.gbase) || "none"; }
    else if (prop === "GradientTo" || prop === "GradientDirection" || (prop === "Background" && e.dataset.gradientto)) {
      if (prop === "Background") e.dataset.gbase = value; else e.dataset[prop.toLowerCase()] = value;
      const g = gradientCss(e);
      e.style.background = g || e.dataset.gbase || "";
    }
    else if (prop === "HoverBackground" || prop === "HoverForeground") { e.dataset[prop.toLowerCase()] = value; restyle(e); }
    else if (prop === "Opacity") e.style.opacity = String(Math.max(0, Math.min(100, Number(value) || 0)) / 100);
    else if (prop === "Text" || prop === "Content" || prop === "Header") setText(e, value);
    else if (css[prop]) e.style[css[prop]] = value;
    else if (prop === "FontSize") e.style.fontSize = value + "px";
    // (the shape and edge of a thing, changed while it runs: a tile made round, a ring put round the winner)
    else if (prop === "CornerRadius") e.style.borderRadius = (parseInt(String(value).split(",")[0], 10) || 0) + "px";
    else if (prop === "BorderBrush") { e.style.borderColor = value; e.style.borderStyle = "solid"; }
    else if (prop === "BorderThickness") { e.style.borderWidth = (parseInt(String(value).split(",")[0], 10) || 0) + "px"; e.style.borderStyle = "solid"; }
    else if (prop === "FontWeight") e.style.fontWeight = String({"Thin": 100, "ExtraLight": 200, "Light": 300, "Normal": 400, "Medium": 500, "SemiBold": 600, "Bold": 700, "ExtraBold": 800, "Black": 900}[value] || value || 400);
    else if (prop === "FontFamily") e.style.fontFamily = value;
    else if (prop === "IsVisible" && e.matches(".vtabp")) {             // a page shown or not: its tab with it
      const t = e.parentNode, k = [...t.querySelectorAll(":scope > .vtabp")].indexOf(e);
      const head = t.querySelectorAll(":scope > .vtabh > button")[k];
      if (head) head.style.display = truthy(value) ? "" : "none";
      e.dataset.hidden = truthy(value) ? "" : "1";
      e.style.display = truthy(value) && String(k) === t.dataset.sel ? "" : "none";
    }
    else if (prop === "IsVisible") e.style.display = truthy(value) ? "" : "none";
    else if (prop === "IsEnabled") { const t = e.matches("label.cb") ? e.querySelector("input") : e; truthy(value) ? t.removeAttribute("disabled") : t.setAttribute("disabled", ""); }
    else if (prop === "IsChecked") e.querySelector("input").checked = truthy(value);
    else if (prop === "ItemsSource" || prop === "Database") {
      let src = VML.sources.find(x => x.name === name);
      if (!src) VML.sources.push(src = { name, src: "", db: "" });
      src[prop === "Database" ? "db" : "src"] = value;
      if (lua) fill(src);
    }
    else if (prop === "IsPassword") e.type = truthy(value) ? "password" : "text";
    else if (prop === "Source") value ? e.setAttribute("src", value) : e.removeAttribute("src");
    else if (prop === "Stretch") e.style.objectFit = { Fill: "fill", UniformToFill: "cover", None: "none" }[value] || "contain";
    else if (e.matches(".grid") && prop === "Columns") fillGrid(e, value.split(",").map(s => s.trim()).filter(Boolean), e._rows);
    else if (e.matches(".grid") && prop === "Items") fillGrid(e, e._cols, value.split(";").filter(s => s.trim()).map(r => r.split("|").map(c => c.trim())));
    else if (e.matches(".grid") && prop === "SelectedIndex") { e._sel = Number(value) >= 0 && Number(value) < e._rows.length ? Number(value) : -1; markGrid(e); }
    else if (e.matches(".tree") && prop === "Items") fillTree(e, value.split(/[,\n]/).map(s => s.trim()).filter(Boolean));
    else if (e.matches(".tree") && prop === "SelectedItem") pickTree(e, value);
    else if (prop === "Watermark") e.placeholder = value;
    else if (prop === "Width") e.style.width = value + "px";
    else if (prop === "Height") e.style.height = value + "px";
    else if (prop === "Canvas.Left") e.style.left = value + "px";
    else if (prop === "Canvas.Top") e.style.top = value + "px";
    else if (prop === "Items") { e.innerHTML = ""; String(value).split(",").map(s => s.trim()).filter(Boolean).forEach(t => e.add(new Option(t))); }
    else if (e.tagName === "SELECT" && prop === "Items") {
      const keep = e.value;
      e.innerHTML = "";
      for (const item of value.split(",").map(t => t.trim()).filter(Boolean)) e.appendChild(new Option(item, item));
      if ([...e.options].some(o => o.value === keep)) e.value = keep;
    }
    else if (prop === "SelectedIndex") e.selectedIndex = Number(value);
    else if (prop === "SelectedItem") e.value = value;
    else if (prop === "ToolTip") e.title = value;
    else e.dataset["p_" + prop.replace(/\W/g, "_")] = value;
    if (watched.has(name) && ["SelectedIndex", "SelectedItem", "Text", "IsChecked", "Items"].includes(prop)) dependents(name);
    return "";
  },
  GetProperty(name, prop) {
    const e = el(name);
    if (!e) return "";
    if (e.matches(".vmde") && prop === "Text") return e.querySelector("textarea").value;
    if (e.matches(".vtabs") && prop === "SelectedIndex") return e.dataset.sel || "0";
    if (e.matches(".vtabp") && prop === "Header") { const strip = e.parentNode, k = [...strip.querySelectorAll(":scope > .vtabp")].indexOf(e); return (strip.querySelectorAll(":scope > .vtabh > button")[k] || {}).textContent || ""; }
    if (e.matches(".sbar") && prop === "Text") return (e.querySelector("span") || {}).textContent || "";
    if (e.matches(".sbar") && prop === "Panels") return [...e.querySelectorAll("span")].map(s => s.dataset.tpl).join("|");
    if (e.matches(".vmd") && prop === "Text") return e._md ?? e.dataset.md ?? "";
    if (prop === "Text" || prop === "Content" || prop === "Header") return textOf(e);
    if (e.matches(".tbtn") && prop === "IsChecked") return e.getAttribute("aria-pressed") === "true" ? "true" : "false";
    if (e.matches(".vcal") && ["Value", "Minimum", "Maximum"].includes(prop)) return e.dataset[{ Value: "value", Minimum: "min", Maximum: "max" }[prop]] || "";
    if (prop === "IsChecked") return e.querySelector("input").checked ? "true" : "false";
    if (e.dataset.type === "Timer") { if (prop === "Interval") return e.dataset.interval; if (prop === "IsEnabled") return e.dataset.on; }
    if (e.matches(".slide") && ["Value", "Minimum", "Maximum"].includes(prop)) return e[{ Value: "value", Minimum: "min", Maximum: "max" }[prop]];
    if (e.matches(".vpick") && ["Value", "Minimum", "Maximum", "Step"].includes(prop)) return e.type === "color" ? e.value.toUpperCase() : e[{ Value: "value", Minimum: "min", Maximum: "max", Step: "step" }[prop]];
    if (e.matches(".pbar") && ["Value", "Minimum", "Maximum"].includes(prop)) return e.dataset[BAR_PROPS[prop]];
    if (e.matches(".grid")) {
      if (prop === "SelectedIndex") return String(e._sel);
      if (prop === "SelectedValue") return gridValue(e);
      if (prop === "SelectedItem") return gridItem(e);
      if (prop === "RowCount") return String(e._rows.length);
    }
    if (e.matches(".tree") && prop === "SelectedItem") return e._path || "";
    if (prop === "Source") return e.getAttribute("src") || "";
    if (prop === "SelectedIndex") return String(e.selectedIndex);
    if (prop === "SelectedItem") return e.selectedIndex >= 0 ? e.options[e.selectedIndex].text : "";
    if (prop === "IsVisible" && e.matches(".vtabp")) return e.dataset.hidden === "1" ? "false" : "true";
    if (prop === "IsVisible") return e.style.display === "none" ? "false" : "true";
    if (prop === "IsEnabled") return (e.matches("label.cb") ? e.querySelector("input") : e).hasAttribute("disabled") ? "false" : "true";
    if (prop === "Width") return String(e.offsetWidth);
    if (prop === "Height") return String(e.offsetHeight);
    return e.dataset["p_" + prop.replace(/\W/g, "_")] || "";
  },
  GetSetting: k => settings[k] ?? "",
  SetSetting(k, v = "") { settings[k] = String(v); keepSetting(k, String(v)); if (dbs[OWN_DB]) dbs[OWN_DB].run("INSERT OR REPLACE INTO settings VALUES (?, ?)", [k, String(v)]); return ""; },
  RunScript: (name, ...args) => run(name, args),
  InfoDialog(msg, title) { alert(msg); return ""; },
  // Markdown in a box over the page: the text itself, a web address, or help:Page (vml/mdview.py)
  ShowMarkdown(source, title = "") { mdBox(source, title); return "true"; },
  // Writing Markdown, with how it looks beside it. In a page the box can't wait for an answer: Save runs the handler
  // with what was written (the desktop returns it as well).
  EditMarkdown(source = "", title = "Edit", saveTo = "", handler = "") { mdBox(String(source || "") || "\n", title, true, handler); return ""; },
  Help(page = "", section = "") {
    const name = String(page).trim().replace(/ /g, "-") || "Home", anchor = String(section).trim().toLowerCase().replace(/ /g, "-").replace(/[^a-z0-9-]/g, "");
    mdBox("help:" + name + (anchor ? "#" + anchor : ""));
    return HELP_WEB + name + (anchor ? "#" + anchor : "");
  },
  ErrorDialog(msg, title) { alert(msg); return ""; },
  ConfirmDialog: (msg, title) => confirm(msg) ? "true" : "false",
  PromptDialog: (title = "", text = "", start = "") => prompt(text || title, start) ?? "",
  // A question with your own answers (buttons: their captions with | between them). A page has only the browser's own
  // boxes: two answers are OK/Cancel, more a numbered list to pick from. Returns the caption picked, or "".
  ChoiceDialog(msg = "", title = "", buttons = "Yes|No|Cancel") {
    const b = String(buttons).split("|").map(s => s.trim()).filter(Boolean);
    if (b.length <= 2) return confirm(String(msg)) ? (b[0] || "OK") : (b[1] || "");
    const got = prompt(String(msg) + "\n\n" + b.map((s, i) => `${i + 1}. ${s}`).join("\n") + "\n\nType its number:", "");
    const n = parseInt(got, 10);
    return n >= 1 && n <= b.length ? b[n - 1] : "";
  },
  SetStatusText(t) { console.log("[status]", t); return ""; },
  ControlExists: name => el(name) ? "true" : "false",
  GetControlType: name => el(name)?.dataset.type ?? "",
  SetMenuItemEnabled(name, on) { return commands.SetProperty(name, "IsEnabled", on); },
  SetMenuItemText(name, t) { return commands.SetProperty(name, "Text", t); },
  ShowContextMenu(name) {
    const m = el(name); if (!m) return "";
    closeMenus(); m.style.display = "block";
    m.style.left = Math.min(lastPointer.x, innerWidth - m.offsetWidth - 4) + "px";
    m.style.top = Math.min(lastPointer.y, innerHeight - m.offsetHeight - 4) + "px";
    return "";
  },
  FormOpen(path) { open(/\.\w+$/.test(path) ? String(path).replace(/\.vml$/i, ".html") : path + ".html", "_blank"); return ""; },
  FormOpenModal(path) { return commands.FormOpen(path); },
  GridSetData(name, json, columns = "") {
    const e = el(name); if (!e || !e.matches(".grid")) return "";
    const [cols, rows] = rowsFrom(json), own = columns.split(",").map(s => s.trim()).filter(Boolean);
    fillGrid(e, own.length === cols.length ? own : cols, rows);
    return String(rows.length);
  },
  GridGetData(name) { const e = el(name); return e && e._rows ? JSON.stringify(e._rows.map(r => Object.fromEntries(e._cols.map((c, i) => [c, r[i] ?? ""])))) : "[]"; },
  // --- the phone. In the Visualised app these go through it; in a browser, through whatever the browser offers.
  DeviceInfo() {
    const ua = navigator.userAgent, screen = { width: window.innerWidth, height: window.innerHeight };
    if (DEV) return JSON.stringify(Object.assign(JSON.parse(DEV.info()), screen));
    return JSON.stringify(Object.assign({ platform: /Android/.test(ua) ? "android-browser" : /iPhone|iPad/.test(ua) ? "ios-browser" : "browser", app: false, online: navigator.onLine }, screen));
  },
  // Asked again while running, it keeps going another six hours (the phone may sleep six hours after the last ask).
  RunInBackground(on = "true") { if (DEV && DEV.background) DEV.background(!/^(false|0|no|)$/i.test(on)); return ""; },
  // The screen's own brightness on a phone, 0 to 100, for an app that is a light or shows a code to scan. ""
  // hands it back to the phone's setting. A browser can't, so nothing happens there.
  Brightness(percent = "") { if (DEV && DEV.brightness) DEV.brightness(percent === "" ? -1 : Math.max(0, Math.min(100, Number(percent) || 0))); return ""; },
  Torch(on = "true") {
    const lit = !/^(false|0|no|)$/i.test(on), lamp = cameraLamp();
    if (lamp) setLamp(lamp, lit); else if (DEV && DEV.torch) DEV.torch(lit);
    return "";
  },
  Speak(text = "") {
    if (DEV && DEV.speak) DEV.speak(text);
    else if (window.speechSynthesis) speechSynthesis.speak(new SpeechSynthesisUtterance(text));
    return "";
  },
  OpenUrl(url) { if (DEV && DEV.open) DEV.open(url); else window.open(url, "_blank"); return ""; },
  // Give the user a file: the phone app puts it in Downloads, a browser downloads it.
  SaveFile(name, text = "") {
    if (DEV && DEV.saveFile) return DEV.saveFile(name, text);
    const a = document.createElement("a");
    a.href = text.startsWith("data:") ? text : URL.createObjectURL(new Blob([text], { type: "text/plain" }));
    a.download = name || "file.txt";
    document.body.appendChild(a); a.click(); a.remove();
    return a.download;
  },
  Vibrate(ms = "200") { const n = Math.max(1, Number(ms) || 200); if (DEV) DEV.vibrate(n); else if (navigator.vibrate) navigator.vibrate(n); return ""; },
  // PhoneTurn(which): Portrait, Landscape, or Any (it turns with the phone). PhoneTurn= on the Window sets it at the start.
  PhoneTurn(which = "Any") {
    const w = String(which).toLowerCase();
    if (DEV && DEV.turn) DEV.turn(w);
    else if (screen.orientation && screen.orientation.lock && w !== "any") screen.orientation.lock(w).catch(() => {});
    else if (screen.orientation && screen.orientation.unlock && w === "any") { try { screen.orientation.unlock(); } catch (e) {} }
    return "";
  },
  KeepAwake(on = "true") {
    const yes = !/^(false|0|no|)$/i.test(on);
    if (DEV) DEV.keepAwake(yes);
    else if (navigator.wakeLock) { if (yes) navigator.wakeLock.request("screen").then(l => { awake = l; }).catch(() => {}); else if (awake) { awake.release(); awake = null; } }
    return "";
  },
  ClipboardSet(text = "") { if (navigator.clipboard) navigator.clipboard.writeText(text).catch(() => {}); return ""; },
  Share(text = "", title = "") {
    if (DEV) DEV.share(text, title);
    else if (navigator.share) navigator.share(title ? { text, title } : { text }).catch(() => {});
    else commands.ClipboardSet(text);
    return "";
  },
  Notify(title = "", text = "") {
    if (DEV) { DEV.notify(title, text); return ""; }
    const show = () => { try { new Notification(title, { body: text }); } catch (err) { alert(title + (text ? "\n\n" + text : "")); } };
    if (!("Notification" in window) || Notification.permission === "denied") alert(title + (text ? "\n\n" + text : ""));
    else if (Notification.permission === "granted") show();
    else Notification.requestPermission().then(p => p === "granted" ? show() : alert(title + (text ? "\n\n" + text : "")));
    return "";
  },
  // The handler is run with the latitude, longitude and how many metres out it might be; or with three blanks and what went wrong.
  GetLocation(handler) {
    const fail = why => run(handler, ["", "", "", why]);
    if (!navigator.geolocation || !window.isSecureContext) { setTimeout(() => fail("Finding where you are needs the Visualised app, or a secure (https) page."), 0); return ""; }
    navigator.geolocation.getCurrentPosition(
      p => run(handler, [String(p.coords.latitude), String(p.coords.longitude), String(Math.round(p.coords.accuracy)), ""]),
      e => fail(e.code === 1 ? "Location wasn't allowed." : "The phone couldn't find where it is."),
      { enableHighAccuracy: true, timeout: 20000, maximumAge: 10000 });
    return "";
  },
  // How watching has gone since it started, in a line, for when a signal reads wrongly: how evenly the camera's
  // pictures came, how long its light took to switch, and how bright the signal was from picture to picture.
  LightReport() {
    const mid = a => a.length ? [...a].sort((x, y) => x - y)[a.length >> 1] : 0, most = a => a.length ? Math.max(...a) : 0;
    const g = seen.gaps, l = seen.lamp;
    return `pictures ${g.length + 1}, usually ${mid(g)} ms apart, longest ${most(g)} ms, over 100 ms ${g.filter(x => x > 100).length} times; `
      + `light switched ${l.length} times, usually in ${mid(l)} ms, slowest ${most(l)} ms, refused ${seen.refused}; `
      + `camera ${watching && watching.video.videoWidth ? watching.video.videoWidth + "x" + watching.video.videoHeight : "off"}; `
      + `levels ${seen.levels.slice(-600).join(" ")}`;
  },
  // Write a line where its maker can see it: the browser's console, and the terminal the designer was started
  // from when the app is being previewed on a phone.
  Log(text = "") {
    console.log("[log]", text);
    if (DEV && DEV.log) DEV.log(text);                   // the phone app keeps it: press and hold the app in its list
    if (window.VML_PREVIEW && location.protocol !== "file:") fetch("/_log?t=" + encodeURIComponent(text.slice(0, 6000))).catch(() => {});
    return "";
  },
  // Put a photo in an Image: straight from the camera, or one chosen from the phone. Then the handler is run, if there is one.
  // The Bluetooth devices the phone is paired with: the handler gets them as JSON (name, address, watched) and
  // a blank, or "[]" and what went wrong.
  BluetoothDevices(handler) {
    if (DEV && DEV.bluetoothDevices) { paired = handler; DEV.bluetoothDevices(); }
    else setTimeout(() => run(handler, ["[]", "Bluetooth devices need the Visualised app on a phone."]), 0);
    return "";
  },
  // Note where the phone is whenever a paired device (a car, say) connects or goes away, even with the app shut.
  // The handler hears "watching", "stopped", or "partly" (the time is noted but not the place) and any problem.
  WatchBluetooth(address, on = "true", handler = "") {
    if (DEV && DEV.bluetoothWatch) { watched_ = handler; DEV.bluetoothWatch(address, !/^(false|0|no|)$/i.test(on)); }
    else if (handler) setTimeout(() => run(handler, ["stopped", "Watching a Bluetooth device needs the Visualised app on a phone."]), 0);
    return "";
  },
  // What has been noted, newest first, as JSON: device, name, what ("connected" or "disconnected"), time (seconds),
  // and for a device that went away latitude, longitude, accuracy and pressure when they could be found.
  BluetoothLog() { return DEV && DEV.bluetoothLog ? DEV.bluetoothLog() : "[]"; },
  // The air pressure in hectopascals: about 0.12 less for every metre climbed, so it tells one floor from the
  // next. "" where there is no barometer, and for the first moment after asking.
  Pressure() { return DEV && DEV.pressure ? DEV.pressure() : ""; },
  // Ask a web address for something: with no body it is fetched, with one it is sent (POST; as JSON when it looks
  // like JSON). The handler gets what came back and a blank, or what came back (if anything) and what went wrong.
  // In the phone app it goes from the phone itself; in a browser the server has to allow the page (CORS).
  Fetch(url, body = "", handler = "") {
    const id = String(++asked);
    if (DEV && DEV.fetch) { if (handler) waitingFor[id] = handler; DEV.fetch(id, String(url), String(body)); return ""; }
    const json = /^\s*[{[]/.test(String(body));
    const init = body === "" ? {} : { method: "POST", body: String(body), headers: { "Content-Type": json ? "application/json" : "text/plain;charset=UTF-8" } };
    fetch(String(url), init)
      .then(r => r.text().then(t => { if (handler) run(handler, [t, r.ok ? "" : "The server said " + r.status + "."]); }))
      .catch(() => { if (handler) run(handler, ["", "It couldn't be reached (or the server doesn't allow this page)."]); });
    return "";
  },
  // A file the app carries with it (named in Carry= on the window): its text, given to the handler with a blank, or
  // a blank and why not. For what is too big to sit in a script (a word list, a table of places): it is read only
  // when asked for, the first time, and needs no internet.
  Carried(name, handler = "") {
    name = String(name);
    const say = (a, b) => setTimeout(() => { if (handler) run(handler, [a, b]); }, 0);
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(name) || !(VML.carry || []).includes(name)) { say("", "The app doesn't carry a file called " + name + "."); return ""; }
    if (carriedText[name] != null) { say(carriedText[name], ""); return ""; }
    (carriedWaiting[name] = carriedWaiting[name] || []).push(say);
    if (carriedWaiting[name].length > 1) return "";
    const tag = document.createElement("script");
    tag.src = "carried/" + name + ".js";
    tag.onerror = () => { (carriedWaiting[name] || []).forEach(f => f("", "The file isn't with the app.")); delete carriedWaiting[name]; };
    document.head.appendChild(tag);
    return "";
  },
  // Sign in with Google or GitHub (provider "google" or "github"). The user's browser opens at the provider's own
  // sign-in, and the handler then gets JSON {provider, id, name, email, picture, token}, or a blank and why not.
  // token is signed by tiny-web: an app's own server can check it (tiny-web.uk/api/oauth.php, action "verify").
  SignIn(provider = "google", handler = "") {
    const say = (a, b) => { if (handler) run(handler, [a, b]); };
    const ask = body => new Promise(done => {
      const text = JSON.stringify(body);
      if (DEV && DEV.fetch) { const id = String(++asked); waitingFor[id] = (a, b) => done(a); DEV.fetch(id, SIGN_IN, text); }
      else fetch(SIGN_IN, { method: "POST", body: text, headers: { "Content-Type": "text/plain;charset=UTF-8" } })
        .then(r => r.text()).then(done, () => done(""));
    });
    const read = t => { try { return JSON.parse(t || ""); } catch (e) { return null; } };
    let tab = null;
    if (!(DEV && DEV.open)) { try { tab = window.open("", "_blank"); } catch (e) { tab = null; } }   // now, while the click still counts
    (async () => {
      const s = read(await ask({ action: "start", provider: String(provider).toLowerCase(), app: document.title || "", v: VML.linkPass || "" }));
      if (!s || !s.ok) { if (tab) tab.close(); return say("", (s && s.error) || "The sign-in service couldn't be reached."); }
      if (DEV && DEV.open) DEV.open(s.url);
      else if (tab) tab.location.href = s.url;
      else return say("", "The browser blocked the sign-in window: allow pop-ups for this page and try again.");
      const until = Date.now() + (s.wait || 600) * 1000;
      while (Date.now() < until) {
        await new Promise(r => setTimeout(r, 2000));
        const p = read(await ask({ action: "poll", code: s.code, secret: s.secret }));
        if (!p) continue;
        if (!p.ok) return say("", p.error || "Not signed in.");
        if (p.done) return say(JSON.stringify(Object.assign({}, p.user, { token: p.token })), "");
      }
      say("", "Signing in took too long.");
    })();
    return "";
  },
  // Send a text message from the phone. The handler gets "sent", or a blank and what went wrong. Only an app
  // exported on its own for Android can (vml apk): its phone will ask the user's leave the first time.
  SmsSend(number, text = "", handler = "") {
    const id = String(++asked);
    if (DEV && DEV.smsSend) { if (handler) waitingFor[id] = handler; DEV.smsSend(id, String(number), String(text)); }
    else if (handler) setTimeout(() => run(handler, ["", "Sending texts needs the app exported for an Android phone."]), 0);
    return "";
  },
  // Hear text messages as they arrive: the handler gets who from and what they said, for each one. A blank
  // "from" means it couldn't, and the text says why. OnSms("") stops. An app exported on its own for Android only.
  OnSms(handler = "") {
    onSms = String(handler || "");
    if (DEV && DEV.smsWatch) DEV.smsWatch(onSms !== "");
    else if (onSms) setTimeout(() => run(onSms, ["", "Texts arrive only in an app exported for an Android phone."]), 0);
    return "";
  },
  // The phone's address book: the handler gets it as JSON, [{"name": ..., "number": ..., "label": "mobile"}, ...] (one entry per number),
  // or a blank and what went wrong. The phone asks the user the first time. An app exported on its own for Android only.
  ReadContacts(handler = "") {
    const id = String(++asked);
    if (DEV && DEV.readContacts) { if (handler) waitingFor[id] = handler; DEV.readContacts(id); }
    else if (handler) setTimeout(() => run(handler, ["", "The address book is read only by an app exported for an Android phone."]), 0);
    return "";
  },
  // A number for a name in the phone's address book (prefer: the number last used for them, if there was one): the
  // handler gets the number, or a blank and why not. An app exported on its own for Android only.
  LookupNumber(name = "", prefer = "", handler = "") {
    const id = String(++asked);
    if (DEV && DEV.lookupNumber) { if (handler) waitingFor[id] = handler; DEV.lookupNumber(id, String(name), String(prefer)); }
    else if (handler) setTimeout(() => run(handler, ["", "Numbers are looked up only by an app exported for an Android phone."]), 0);
    return "";
  },
  // Adds to the phone's address book or changes it: a new contact (oldName blank), or oldName renamed to name, with
  // number added if given. The handler gets the name, or a blank and why not. An app exported for Android only.
  // A folder on an SSH server. On a phone it appears in the Files app (and every app's "open file"), as Google Drive
  // does; on a computer it is a drive (vml/sshdrive.py). handler gets (name, state, detail): connecting, mounted,
  // offline, error, off, and (name, "hostkey", fingerprint) the first time a server is met. In the Visualised app on a
  // phone, or an app exported for Android.
  SshMount(drive = "{}", handler = "") {
    let d = {}; try { d = JSON.parse(String(drive)); } catch (e) { return "That drive isn't JSON."; }
    const name = String(d.name || d.host || "");
    if (handler) onSshDrive = String(handler);
    if (DEV && DEV.sshMount) DEV.sshMount(JSON.stringify(Object.assign(d, { name })));
    else if (handler) setTimeout(() => run(handler, [name, "error", "SSH drives need the computer app, or one exported for an Android phone."]), 0);
    return "";
  },
  // Try a drive without adding it: handler gets (name, "ok", what it reached, the server's key) or (name, "error", why, "").
  SshTest(drive = "{}", handler = "") {
    let d = {}; try { d = JSON.parse(String(drive)); } catch (e) { return "That drive isn't JSON."; }
    const name = String(d.name || d.host || "");
    if (handler) onSshTest = String(handler);
    if (DEV && DEV.sshTest) DEV.sshTest(JSON.stringify(Object.assign(d, { name })));
    else if (handler) setTimeout(() => run(handler, [name, "error", "SSH drives need the computer app, or the phone app.", ""]), 0);
    return "";
  },
  // This phone's storage as a drive on your computers (Mountie's "Share this phone"): on "1" starts a small SFTP
  // server (user "phone", the password PhoneShareStatus shows), "0" stops it. handler gets ("on", status JSON),
  // ("off", ""), ("error", why) or ("files", "") when the phone's Settings opened at All files access, to turn on
  // first. In the Visualised app on a phone, or an app exported for Android.
  PhoneShare(on = "1", handler = "") {
    if (handler) onPhoneShare = String(handler);
    if (!(DEV && DEV.phoneShare)) {
      if (handler) setTimeout(() => run(handler, ["error", "Sharing a phone works in the phone app."]), 0);
      return "";
    }
    const said = DEV.phoneShare(String(on) === "0" || String(on).toLowerCase() === "false" ? "0" : "1");
    if (said === "files" && handler) setTimeout(() => run(handler, ["files", ""]), 0);
    return said;
  },
  // {on, files, address, addresses, port, user, password, fingerprint, name, phone} as JSON; phone false off a phone.
  PhoneShareStatus() {
    if (!(DEV && DEV.phoneShareStatus)) return JSON.stringify({ phone: false, on: false });
    const s = JSON.parse(DEV.phoneShareStatus()); s.phone = true; return JSON.stringify(s);
  },
  // A new password for sharing this phone: returns it (a computer with the old one has to be told the new one).
  // Ask on this phone before a paired computer opens it: "1" (as it starts) or "0".
  PhoneShareAsk(on = "1") { if (DEV && DEV.phoneShareAsk) DEV.phoneShareAsk(String(on) === "0" || String(on).toLowerCase() === "false" ? "0" : "1"); return ""; },
  PhonePairCode() { return ""; },    // (a computer's: the code a phone scans to pair with it)
  // Pair this phone with a computer, from the code its Mountie showed (scanned): "" when paired, or why not.
  PhoneSharePair(code = "") { return DEV && DEV.phoneSharePair ? DEV.phoneSharePair(String(code)) : "Pairing works in the phone app."; },
  // Forget a paired computer: it can't get in any more.
  PhoneShareForget(name = "") { if (DEV && DEV.phoneShareForget) DEV.phoneShareForget(String(name)); return ""; },
  PhonesNearby() { return "[]"; },   // (a computer finds phones: Mountie's Phone tab on the desktop)
  PhoneSharePassword() { return DEV && DEV.phoneSharePassword ? DEV.phoneSharePassword() : ""; },
  DiskList() { return "[]"; },
  DiskInfo(path = "") { return "{}"; },
  FolderPreview(path = "") { return "{\"error\":\"Not in a browser\"}"; },
  IgnoreUsual() { return "[]"; },
  OpenTerminal() { return "Not in a browser."; },
  DiskMount(item = "{}", handler = "") {
    let d = {}; try { d = JSON.parse(String(item)); } catch (e) { return "That isn't JSON."; }
    if (handler) setTimeout(() => run(handler, [String(d.name || ""), "error", "Disk images open in the computer app."]), 0);
    return "";
  },
  DiskUnmount(item = "", handler = "") { return ""; },
  SshAllowSudo(drive = "{}", password = "", handler = "") {
    let d = {}; try { d = JSON.parse(String(drive)); } catch (e) { return "That drive isn't JSON."; }
    if (handler) setTimeout(() => run(handler, [String(d.name || d.host || ""), "error", "Acting as another user works from a computer for now."]), 0);
    return "";
  },
  SshUnmount(name = "") { if (DEV && DEV.sshUnmount) DEV.sshUnmount(String(name)); return ""; },
  SshStatus(name = "") { return DEV && DEV.sshStatus ? String(DEV.sshStatus(String(name))) : (name ? '{"state":"off","detail":""}' : "{}"); },
  SshMethods() { return JSON.stringify({ android: !!(DEV && DEV.sshMount), winfsp: false, webdav: false, sshfs: false, windows: false, letters: [], keys: [], agent: false }); },
  OpenFolder(path = "") { return "Folders open in the computer app."; },
  // The user picks a file; handler gets (its name, its text). (A key on a phone, a list, a config...)
  PickTextFile(handler = "") {
    const input = document.createElement("input");
    input.type = "file";
    input.style.display = "none";
    input.onchange = () => {
      const f = input.files && input.files[0];
      input.remove();
      if (!f) return;
      if (f.size > 1048576) { run(handler, [f.name, "", "That file is too big to read as text."]); return; }
      const rd = new FileReader();
      rd.onload = () => run(handler, [f.name, String(rd.result || ""), ""]);
      rd.onerror = () => run(handler, [f.name, "", "That file couldn't be read."]);
      rd.readAsText(f);
    };
    document.body.appendChild(input);
    input.click();
    return "";
  },
  // A tray icon and starting with the computer belong to computers: on a phone and in a browser they quietly do nothing.
  Tray(tooltip = "", menu = "", handler = "") { return ""; },
  TrayMessage(title = "", text = "") { return ""; },
  StartAtBoot(on = "true") { return "off"; },
  LaunchedAtBoot() { return "false"; },
  Quit() { if (DEV && DEV.quit) DEV.quit(); return ""; },
  SaveContact(name = "", number = "", oldName = "", handler = "") {
    const id = String(++asked);
    if (DEV && DEV.saveContact) { if (handler) waitingFor[id] = handler; DEV.saveContact(id, String(name), String(number), String(oldName)); }
    else if (handler) setTimeout(() => run(handler, ["", "The address book is changed only by an app exported for an Android phone."]), 0);
    return "";
  },
  // Names for some numbers from the phone's address book, and nothing else from it: numbers is a JSON list, and the
  // handler gets a JSON object of number: name ("" where the address book has none), or a blank and what went wrong.
  // The phone asks the user the first time. An app exported on its own for Android only.
  LookupNames(numbers = "[]", handler = "") {
    const id = String(++asked);
    if (DEV && DEV.lookupNames) { if (handler) waitingFor[id] = handler; DEV.lookupNames(id, String(numbers)); }
    else if (handler) setTimeout(() => run(handler, ["", "Names are looked up only by an app exported for an Android phone."]), 0);
    return "";
  },
  // Hear messages that arrive in the phone's messaging apps (Google Messages, Samsung Messages), RCS chats included,
  // read from their notices: the handler gets who from (a number, or the name the phone shows) and what they said.
  // A blank "from" means it can't yet, and the text says why: the user has to turn on notification access for the
  // app, which the phone offers the first time. OnMessages("") stops. An app exported on its own for Android only.
  OnMessages(handler = "") {
    onMessages = String(handler || "");
    if (DEV && DEV.messagesWatch) DEV.messagesWatch(onMessages !== "");
    else if (onMessages) setTimeout(() => run(onMessages, ["", "Messages arrive only in an app exported for an Android phone."]), 0);
    return "";
  },
  // Hear push messages from the app's own server, through Firebase. firebase is the app's Firebase project as JSON
  // {"project", "app", "key", "sender"} (its public values: no google-services.json). The handler gets ("token",
  // this phone's push address, to give to the server), ("message", the push's data as JSON), or a blank and what
  // went wrong. OnPush("") stops. An app exported on its own for Android only (it is built from the push template).
  // With no firebase given, the app uses Visualised's own push service: the handler gets ("address", this phone's
  // push address: give it to whoever should reach it), then ("message", the text, the sender's address) for each
  // PushSend to it. Google only carries a wake-up; the text waits at tiny-web for the phone to collect.
  OnPush(handler = "", firebase = "") {
    onPush = String(handler || "");
    pushRelay = onPush !== "" && !String(firebase || "").trim();
    if (pushRelay) firebase = PUSH_FIREBASE;
    if (DEV && DEV.pushWatch) DEV.pushWatch(onPush ? String(firebase || "") : "");
    else if (onPush) setTimeout(() => run(onPush, ["", "Pushes arrive only in an app exported for an Android phone."]), 0);
    return "";
  },
  // Send a short text to a push address (one an app got from OnPush): the phone is woken and its OnPush handler
  // gets ("message", text, this app's own push address). Works from a phone, a computer or a web page; only copies
  // of the same app can reach each other. The handler gets "sent", or a blank and why not.
  PushSend(address = "", text = "", handler = "") {
    (async () => {
      try {
        const me = await pushAddress();
        const d = await pushAsk({ action: "send", from: me.address, secret: me.secret, to: String(address), text: String(text) });
        if (handler) run(handler, d && d.ok ? ["sent", ""] : ["", (d && d.error) || "The push service couldn't be reached."]);
      } catch (err) { if (handler) run(handler, ["", err.message]); }
    })();
    return "";
  },
  // A QR code for some text (an address, or a link's code), as a picture: a data: address to give an Image as
  // its Source. Up to 213 characters. "" if it is too long.
  QrCode(text = "", scale = "6") {
    const m = qrMatrix(String(text));
    if (!m) { console.warn("QrCode: that is too long for a QR code made here (213 characters at most)"); return ""; }
    const n = m.length, k = Math.max(1, Math.round(Number(scale) || 6)), c = document.createElement("canvas");
    c.width = c.height = (n + 8) * k;
    const g = c.getContext("2d");
    g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height);          // with the quiet margin a scanner needs
    g.fillStyle = "#000";
    for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) if (m[y][x]) g.fillRect((x + 4) * k, (y + 4) * k, k, k);
    return c.toDataURL("image/png");
  },
  // Read a QR code with the camera and hand the handler what it says; or a blank and what went wrong. Where
  // there is no camera that can (a computer, some browsers) the user is asked to paste what the code says.
  ScanCode(handler, prompt_ = "") {
    const done = (text, problem = "") => setTimeout(() => run(handler, [text, problem]), 0);
    const ask = () => { const t = prompt(prompt_ || "Paste the code here:", ""); done((t || "").trim(), t ? "" : "Nothing was given."); };
    const own = DEV && DEV.readCode;          // the Visualised app reads codes itself: a phone's web view can't be counted on to
    if (!(own || "BarcodeDetector" in window) || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.isSecureContext) { ask(); return ""; }
    const box = document.createElement("div");
    box.id = "vml_scan";
    box.style.cssText = "position:fixed;inset:0;z-index:99997;background:#000;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;font:15px system-ui,sans-serif;color:#fff";
    const v = document.createElement("video");
    v.muted = true; v.playsInline = true; v.setAttribute("playsinline", "");
    v.style.cssText = "width:min(86vw,60vh);height:min(86vw,60vh);object-fit:cover;border-radius:14px;background:#111";
    const say = document.createElement("div"); say.textContent = prompt_ || "Point the camera at the code";
    const row = document.createElement("div"); row.style.cssText = "display:flex;gap:10px";
    const btn = (label, go) => { const b = document.createElement("button"); b.textContent = label; b.style.cssText = "font:inherit;padding:9px 18px;border-radius:9px;border:0;background:#fff;color:#111"; b.onclick = go; row.appendChild(b); };
    let stream = null, over = false, timer = 0;
    const finish = (text, problem) => { if (over) return; over = true; clearInterval(timer); if (stream) stream.getTracks().forEach(t => t.stop()); box.remove(); if (text !== null) done(text, problem); };
    btn("Paste it instead", () => { finish(null); ask(); });
    btn("Cancel", () => finish("", "Nothing was scanned."));
    box.append(say, v, row); document.body.appendChild(box);
    navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false }).then(s => {
      if (over) { s.getTracks().forEach(t => t.stop()); return; }
      stream = s; v.srcObject = s; v.play().catch(() => {});
      let reader = null, told = false;
      try { if ("BarcodeDetector" in window) reader = new BarcodeDetector({ formats: ["qr_code"] }); } catch (err) { reader = null; }
      const shot = document.createElement("canvas");
      const look = () => {                    // the picture as brightness alone, small enough to hand over quickly
        const k = Math.min(1, 720 / Math.max(v.videoWidth, v.videoHeight)), w = Math.round(v.videoWidth * k), h = Math.round(v.videoHeight * k);
        shot.width = w; shot.height = h;
        const g = shot.getContext("2d", { willReadFrequently: true });
        g.drawImage(v, 0, 0, w, h);
        const d = g.getImageData(0, 0, w, h).data;
        let s = "";
        for (let i = 0; i < d.length; i += 4) s += String.fromCharCode((d[i] * 77 + d[i + 1] * 150 + d[i + 2] * 29) >> 8);
        const text = DEV.readCode(btoa(s), w, h);
        if (text) finish(String(text), "");
      };
      timer = setInterval(() => {
        if (!v.videoWidth || over) return;
        if (own) { try { look(); } catch (err) { if (!told) { told = true; commands.Log("ScanCode: " + err); } } return; }
        reader.detect(v).then(found => { if (found.length && found[0].rawValue) finish(String(found[0].rawValue), ""); })
          .catch(err => { if (!told) { told = true; commands.Log("ScanCode: " + err); } });
      }, own ? 350 : 250);
    }).catch(err => { finish(null); if (err && err.name === "NotAllowedError") done("", "The camera wasn't allowed."); else ask(); });
    return "";
  },
  // Link: this app talking to another, anywhere, with nobody between able to read it. With no code a new link is
  // started and its code returned, to show the other app; with a code, that link is joined. The handler is run
  // with "joined" when the other side arrives, "message" and the text when it sends, "left" when it closes, and
  // "error" and what went wrong. start: "start" to be given the messages of the last day too.
  Link(handler, code = "", start = "") {
    commands.LinkClose();
    const tell = (what, text = "") => setTimeout(() => run(handler, [what, text]), 0);
    if (!window.crypto || !crypto.subtle) { tell("error", "A link needs a secure page: the Visualised app, or an https address."); return ""; }
    code = linkCodeIn(code);
    if (!code) { const r = crypto.getRandomValues(new Uint8Array(32)); code = "VL1" + btoa(String.fromCharCode(...r)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""); }
    let secret;
    try {
      if (!code.startsWith("VL1")) throw 0;
      secret = Uint8Array.from(atob(code.slice(3).replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
      if (secret.length !== 32) throw 0;
    } catch (err) { tell("error", "That isn't a link code."); return ""; }
    const mine = link = { code, tell, sender: [...crypto.getRandomValues(new Uint8Array(8))].map(b => b.toString(16).padStart(2, "0")).join(""),
      relay: window.VML_LINK_URL || "https://visualised.io/link/", count: 0, seen: {}, since: start === "start" ? 0 : -1, active: Date.now(),
      failing: 0, timer: 0, closed: false, queue: Promise.resolve(), ready: null, takes: Promise.resolve(), pending: [], polling: false, pushing: false };
    mine.ready = linkKeys(secret).then(([channel, key]) => { mine.channel = channel; mine.key = key; });
    mine.ready.then(async () => {
      try {
        if (mine.since < 0) mine.since = Number((await linkCall(mine, "&since=-1")).seq) || 0;
        await linkPost(mine, "hello");
      } catch (err) { tell("error", err.message || "The relay couldn't be reached."); }
      linkPoll(mine);
      linkPush(mine);
    }).catch(() => tell("error", "This page can't make a link."));
    return code;
  },
  // Agree a link with another app by pressing together: both run this within a few seconds of each other. The
  // handler is run with "words" and three words, which the other app shows too; when they are the same,
  // LinkAccept opens the link. Or with "error" and what went wrong.
  LinkPair(handler) {
    commands.LinkClose();
    const tell = (what, text = "") => setTimeout(() => run(handler, [what, text]), 0);
    if (!window.crypto || !crypto.subtle) { tell("error", "A link needs a secure page: the Visualised app, or an https address."); return ""; }
    const mine = link = { pairing: true, handler, code: "", tell, relay: window.VML_LINK_URL || "https://visualised.io/link/", closed: false };
    linkPair(mine).then(words => { if (!mine.closed) tell("words", words); })
      .catch(err => { if (!mine.closed) tell("error", err && err.told ? err.message : "The pairing went wrong. Press together again."); });
    return "true";
  },
  LinkAccept() {
    const mine = link;
    if (!mine || !mine.pairing || !mine.code) return "";
    return commands.Link(mine.handler, mine.code);
  },
  LinkSend(text = "") {
    const mine = link;
    if (!mine || mine.pairing) return "";
    mine.queue = mine.queue.then(() => mine.ready).then(() => linkPost(mine, "msg", String(text))).catch(err => mine.tell("error", err.message || "The relay couldn't be reached."));
    return "true";
  },
  LinkCode: () => link && !link.pairing ? link.code : "",
  // What to show as a QR code so any phone's camera can join this link: an address that opens this app with the
  // code after the #, where no web server sees it. The app has to be on the web: this page's own address if it
  // is, or the Window's WebAddress. Otherwise the code itself.
  LinkAddress(code = "") {
    code = String(code || "") || commands.LinkCode();
    if (!code) return "";
    const here = /^https:$/.test(location.protocol) && !/\.invalid$/.test(location.hostname) ? location.origin + location.pathname : "";
    const app = String(VML.webAddress || "").startsWith("https://") ? VML.webAddress.split("#")[0] : here;
    return app ? "https://visualised.io/open.html#" + encodeURIComponent(app + "#" + code) : code;
  },
  // The link code this app was opened with (from an address made by LinkAddress), once; "" otherwise.
  LinkInvite() { const code = linkInvite; linkInvite = ""; return code; },
  LinkClose() {
    const mine = link;
    if (!mine) return "";
    link = null; mine.closed = true; clearTimeout(mine.timer);
    if (mine.push) { mine.push.close(); mine.push = null; }
    if (mine.key) linkPost(mine, "bye").catch(() => {});
    return "";
  },
  // Hear what the user says and hand the handler the words; or a blank and what went wrong.
  Listen(handler, prompt = "") {
    if (DEV && DEV.listen) { heard = handler; DEV.listen(prompt); return ""; }
    const R = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!R) { setTimeout(() => run(handler, ["", "This browser can't listen. The Visualised app on a phone can."]), 0); return ""; }
    const r = new R(); let told = false;
    const tell = (words, problem) => { if (!told) { told = true; run(handler, [words, problem]); } };
    r.onresult = e => tell(e.results[0][0].transcript, "");
    r.onerror = e => tell("", e.error === "not-allowed" ? "The microphone wasn't allowed." : "Nothing was heard.");
    r.onend = () => tell("", "Nothing was heard.");
    try { r.start(); } catch (err) { tell("", "Listening couldn't start."); }
    return "";
  },
  // Signal with light: pattern is milliseconds on, off, on, off... The phone app uses the torch; a browser lights
  // the whole screen, which a phone's camera reads just as well. The handler runs when it is done. "" stops it.
  Flash(pattern = "", handler = "") {
    const steps = pattern.split(/[,\s]+/).filter(t => t !== "").map(Number).filter(n => isFinite(n) && n >= 0);
    stopFlash();
    const lamp = cameraLamp();
    if (lamp) {                                  // the camera is watching and can work its own light: both at once
      if (DEV && DEV.flash) DEV.flash("");
      if (!steps.length) return "";
      flashing = { box: null, timer: 0, lamp };
      let at = 0;
      const turn = () => {
        if (at >= steps.length) { stopFlash(); if (handler) run(handler, []); return; }
        setLamp(lamp, at % 2 === 0);
        flashing.timer = setTimeout(turn, steps[at++]);
      };
      turn();
      return "";
    }
    if (DEV && DEV.flash) {
      // The torch can't be lit while the camera has hold of it, so watching stops for the length of the signal.
      flashed = steps.length ? handler : "";
      resume = steps.length && watching ? watching.asked : null;
      if (resume) stopWatching();
      const go = () => DEV.flash(steps.join(","));
      if (resume) setTimeout(go, 400); else go();              // (the camera takes a moment to let go)
      return "";
    }
    if (!steps.length) return "";
    const box = document.createElement("div");
    box.id = "vml_flash";
    box.style.cssText = "position:fixed;inset:0;z-index:99998;background:#000";
    document.body.appendChild(box);
    flashing = { box, timer: 0 };
    let i = 0;
    const next = () => {
      if (i >= steps.length) { stopFlash(); if (handler) run(handler, []); return; }
      box.style.background = i % 2 === 0 ? "#fff" : "#000";
      flashing.timer = setTimeout(next, steps[i++]);
    };
    next();
    return "";
  },
  // Watch for a light going on and off through the camera: whatever in the picture is flashing. Each change
  // runs the handler with "on" or "off" and how many milliseconds the state before it lasted; with "new" when a
  // light is found (anything read before was something else; how this one began follows at once); or with "error",
  // 0 and what went wrong. where: a control to show the camera's picture over, to aim by. No handler stops it.
  // AndroidTv(what, a, b, handler): drive an Android TV (or Google TV) straight from the phone, as Google's own
  // remote app does. The handler gets the answer and, if it couldn't, why not.
  //   "find"            what smart TVs are on this network: JSON [{"host": "192.168.1.20", "kind": "androidtv"}, ...]
  //                     (kind is androidtv, roku or samsung: only androidtv is driven by this command)
  //   "pair", host, name   ask the set to pair: it shows a six-character code, and calls this phone name. Answer "code".
  //   "code", typed     the code from the set's screen. Answer "paired". Needed once: the set remembers the phone.
  //   "key", host, codes   press keys: Android key codes, "24" (volume up) or "1,4" (one after another). Answer "ok";
  //                     the problem is "not paired" when the set doesn't know this phone.
  //   "power", host, "on" or "off"   have the set on, or in standby, whichever it is now. Answer "ok".
  //   "state", host     whether the set is on: "on", "off", or "" if it hasn't said.
  //   "app", host, link   open an app, or a page in one: "market://launch?id=com.netflix.ninja". Answer "ok".
  AndroidTv(what = "", a = "", b = "", handler = "") {
    if (DEV && DEV.androidTv) { const id = String(++asked); if (handler) waitingFor[id] = handler; DEV.androidTv(id, String(what), String(a), String(b)); }
    else if (handler) setTimeout(() => run(handler, ["", "Driving a TV needs the phone app."]), 0);
    return "";
  },
  // TapoPlug(what, host, email, password, handler): switch a TP-Link Tapo smart plug or bulb from the phone, over the
  // home Wi-Fi. The owner must have turned on Third-Party Compatibility in the Tapo app. email and password are
  // their TP-Link account's: the device checks them (they never leave the network). The handler gets the answer
  // and, if it couldn't, why not ("not yours": the device doesn't know that account).
  //   "find", "", email, password     their devices on this network: JSON [{"host", "name", "model", "on"}, ...]
  //   "on" / "off" / "toggle" / "state", host, email, password     answers how it now is: "on" or "off"
  //   and for a bulb (each turns it on, and answers "on"): "bright:60" (1 to 100), "up" / "down" (a fifth brighter
  //   or dimmer), "colour:240:100" (hue 0 to 359, then how strong, 0 to 100), "white:2700" (2500 warm to 6500 cool)
  TapoPlug(what = "", host = "", email = "", password = "", handler = "") {
    if (DEV && DEV.tapoPlug) { const id = String(++asked); if (handler) waitingFor[id] = handler;
      if (String(what) === "find") DEV.tapoPlug(id, "find", String(email), String(password), ""); else DEV.tapoPlug(id, String(what), String(host), String(email), String(password)); }
    else if (handler) setTimeout(() => run(handler, ["", "Switching a plug needs the phone app."]), 0);
    return "";
  },
  // LanRequest(method, url, headers, body, handler, tag): one web request to a device on the local network, from the
  // phone itself (a page can't: browsers don't let one talk to the network it is on). For an app's own driver of a
  // device, in Lua: nothing here knows what any device is. url is the device by its number (http://192.168.1.60/...,
  // or https: its certificate is taken on trust); headers are lines ("Cookie: a=b"); body is hex, and so is the
  // answer's, so that no byte is lost on the way. Redirects aren't followed. The handler (a script, or a Lua
  // function) gets tag (whatever was given, to tell one answer from another), the status ("200"), the body as hex,
  // the answer's headers as lines (names in small letters) and, if it couldn't, why not.
  LanRequest(method = "GET", url = "", headers = "", body = "", handler = "", tag = "") {
    if (DEV && DEV.lanRequest) { const id = String(++asked); if (handler) lanWaiting[id] = [handler, String(tag)]; DEV.lanRequest(id, String(method), String(url), String(headers), String(body)); }
    else if (handler) setTimeout(() => run(handler, [String(tag), "", "", "", "Reaching a device on the network needs the phone app."]), 0);
    return "";
  },
  // LanScan(ports, handler, tag): what on this network (and the phone's own hotspot) has one of these ports open
  // ("80" or "80,8080"): the handler gets tag, JSON [{"host": "192.168.1.60", "port": 80}, ...] and, if it couldn't,
  // why not. It takes a few seconds. A driver then asks each one what it is.
  LanScan(ports = "", handler = "", tag = "") {
    if (DEV && DEV.lanScan) { const id = String(++asked); if (handler) lanWaiting[id] = [handler, String(tag)]; DEV.lanScan(id, String(ports)); }
    else if (handler) setTimeout(() => run(handler, [String(tag), "", "Looking over the network needs the phone app."]), 0);
    return "";
  },
  // LanDiscover(handler, tag): what on this network says what it is, asked the way home devices agree on (TVs,
  // speakers, routers, printers): the handler gets tag, JSON [{"host", "name", "maker", "model", "server"}, ...] in the
  // device's own words and, if it couldn't, why not. About four seconds.
  LanDiscover(handler = "", tag = "") {
    if (DEV && DEV.lanDiscover) { const id = String(++asked); if (handler) lanWaiting[id] = [handler, String(tag)]; DEV.lanDiscover(id); }
    else if (handler) setTimeout(() => run(handler, [String(tag), "", "Asking devices what they are needs a newer phone app."]), 0);
    return "";
  },
  // Crypt(what, a, b, c): the arithmetic a device's protocol asks for, hex in and hex out, at once; "" if it can't
  // be done. "sha1" / "sha256" / "md5" (data); "hmac-sha256" (key, data); "aes-cbc-encrypt" / "aes-cbc-decrypt"
  // (key, iv, data: padded as PKCS7); "random" (how many bytes).
  Crypt(what = "", a = "", b = "", c = "") { return DEV && DEV.crypt ? String(DEV.crypt(String(what), String(a), String(b), String(c)) || "") : ""; },
  // WatchSound(handler, sensitivity): listen for a sound that stands out from the room (a grunt, a clap, a call):
  // each one runs handler with "sound" and how loud it was (0 to 100); or with "error", 0 and what went wrong.
  // sensitivity is 1 (only a loud one) to 10 (a quiet one will do). A sound that goes on for seconds is taken to be
  // the room (a telly turned up), not a signal. No handler stops listening. See HushSound.
  WatchSound(handler = "", sensitivity = "5") {
    stopHearing();
    if (!handler) return "";
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.isSecureContext) {
      run(handler, ["error", "0", "The microphone needs the Visualised app, or a secure (https) page."]); return "";
    }
    const mine = hearing = { asked: [handler, sensitivity] };
    navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false }, video: false }).then(stream => {
      if (hearing !== mine) { stream.getTracks().forEach(t => t.stop()); return; }
      const Ctx = window.AudioContext || window.webkitAudioContext, ctx = new Ctx(), an = ctx.createAnalyser();
      an.fftSize = 1024; ctx.createMediaStreamSource(stream).connect(an);
      mine.stream = stream; mine.ctx = ctx;
      const buf = new Float32Array(an.fftSize), s = Math.min(10, Math.max(1, Number(sensitivity) || 5));
      const ratio = 6 - s * 0.4;                       // how many times the room's own level a sound must be: 5.6 down to 2
      const least = 0.06 - s * 0.005;                  // and never quieter than this (of 1): 0.055 down to 0.01
      let floor = 0.01, over = 0, quiet = 1000, last = performance.now();
      mine.timer = setInterval(() => {
        if (hearing !== mine) return;
        an.getFloatTimeDomainData(buf);
        let sum = 0; for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
        const level = Math.sqrt(sum / buf.length), now = performance.now(), dt = now - last; last = now;
        if (now < hushUntil) { over = 0; return; }     // the app is making a noise of its own: don't hear it
        if (level > Math.max(least, floor * ratio)) {
          over += dt;
          if (over >= 60 && quiet >= 250) { quiet = 0; run(handler, ["sound", String(Math.min(100, Math.round(level * 300))), ""]); }
          if (over >= 3000) { floor = level; over = 0; }           // it hasn't stopped: this is the room now
        } else {
          over = 0; quiet += dt;
          floor += (level - floor) * Math.min(1, dt / 2000);        // the room's level, learnt slowly and only from quiet
        }
      }, 30);
    }).catch(err => {
      if (hearing === mine) { hearing = null; run(handler, ["error", "0", "The microphone couldn't be used: " + (err && err.message || err)]); }
    });
    return "";
  },
  // HushSound(milliseconds): WatchSound hears nothing for this long from now. Call it just before the app makes a
  // sound of its own (Speak), so it doesn't answer itself.
  HushSound(ms = "0") { hushUntil = Math.max(hushUntil, performance.now() + (Number(ms) || 0)); return ""; },
  WatchLight(handler = "", where = "") {
    stopWatching();
    if (!handler) return "";
    const fail = why => setTimeout(() => run(handler, ["error", "0", why]), 0);
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.isSecureContext) { fail("The camera needs the Visualised app, or a secure (https) page."); return ""; }
    const mine = watching = { stream: null, video: document.createElement("video"), timer: 0, asked: [handler, where] };
    const v = mine.video;
    v.muted = true; v.playsInline = true; v.setAttribute("playsinline", "");
    const over = where ? el(where) : null;
    if (over && over.parentElement) {
      v.style.cssText = `position:absolute;left:${over.offsetLeft}px;top:${over.offsetTop}px;width:${over.offsetWidth}px;height:${over.offsetHeight}px;object-fit:cover;z-index:5;background:#000`;
      over.parentElement.appendChild(v);
    }
    navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment", width: { ideal: 640 }, height: { ideal: 480 }, frameRate: { ideal: 60 } }, audio: false }).then(stream => {
      if (watching !== mine) { stream.getTracks().forEach(t => t.stop()); return; }
      mine.stream = stream; v.srcObject = stream; v.play().catch(() => {});
      const tell = (state, ms) => run(handler, [state, String(Math.round(ms)), ""]);
      const W = 320, H = 240, c = document.createElement("canvas"); c.width = W; c.height = H;
      const g = c.getContext("2d", { willReadFrequently: true }), lum = new Uint8Array(W * H), watcher = new LightWatcher(W, H, tell), finder = watcher.finder;
      const ring = document.createElement("div");                  // shows what it has taken to be the signal
      ring.style.cssText = "position:absolute;width:26px;height:26px;margin:-13px 0 0 -13px;border:2px solid #FDE047;border-radius:50%;z-index:6;display:none;pointer-events:none;box-shadow:0 0 0 1px rgba(0,0,0,.5)";
      if (v.parentElement) { v.parentElement.appendChild(ring); mine.ring = ring; }
      seen.gaps = []; seen.lamp = []; seen.levels = []; seen.refused = 0; seen.last = 0;
      const look = time => {
        if (watching !== mine || !v.videoWidth) return;
        if (seen.last) { seen.gaps.push(Math.round(time - seen.last)); if (seen.gaps.length > 3000) seen.gaps.shift(); }
        seen.last = time;
        g.drawImage(v, 0, 0, W, H);
        const px = g.getImageData(0, 0, W, H).data;
        for (let i = 0, j = 0; i < lum.length; i++, j += 4) lum[i] = (px[j] * 2 + px[j + 1] * 5 + px[j + 2]) >> 3;
        const level = watcher.feed(lum, time);
        if (window.VML_RECORD) record(time, finder);
        seen.levels.push(Math.round(level)); if (seen.levels.length > 3000) seen.levels.shift();
        const spot = finder.spot;
        if (!spot || !mine.ring) { ring.style.display = "none"; return; }
        // the picture fills its box and is cropped to fit, so the spot is placed the same way
        const k = Math.max(v.offsetWidth / v.videoWidth, v.offsetHeight / v.videoHeight);
        ring.style.left = v.offsetLeft + (v.offsetWidth - v.videoWidth * k) / 2 + spot.x * v.videoWidth * k + "px";
        ring.style.top = v.offsetTop + (v.offsetHeight - v.videoHeight * k) / 2 + spot.y * v.videoHeight * k + "px";
        ring.style.display = "block";
      };
      if (v.requestVideoFrameCallback && v.parentElement) {      // once for each picture the camera takes, timed by the camera
        const each = (now, frame) => { if (watching !== mine) return; look(frame && frame.captureTime ? frame.captureTime : now); v.requestVideoFrameCallback(each); };
        v.requestVideoFrameCallback(each);
      } else mine.timer = setInterval(() => look(performance.now()), 30);
    }).catch(err => { if (watching === mine) { stopWatching(); fail(err && err.name === "NotAllowedError" ? "The camera wasn't allowed." : "The camera couldn't be started."); } });
    return "";
  },
  TakePhoto(image, handler = "") { return photo(image, handler, true); },
  PickPhoto(image, handler = "") { return photo(image, handler, false); },
  ProjectName() { return VML.project || ""; },
  SetDialogResult() { return ""; },
  CloseSelf() { window.close(); return ""; },
  AppExit() { window.close(); return ""; },
};
const DEV = window.VisualisedDevice || null;    // there when the page is running in the Visualised app on a phone
let heard = "", flashed = "", flashing = null, watching = null, resume = null, paired = "", watched_ = "";
let hearing = null, hushUntil = 0;                 // WatchSound: what is listening, and until when it is deaf
function stopHearing() {
  const h = hearing; hearing = null;
  if (!h) return;
  clearInterval(h.timer);
  if (h.stream) h.stream.getTracks().forEach(t => t.stop());
  if (h.ctx) h.ctx.close().catch(() => {});
}
let asked = 0, onSms = "", onPush = "", onMessages = "", pushRelay = false, onSshDrive = "", onSshTest = "", onPhoneShare = "";
// Visualised's own push service (OnPush with no firebase of the app's own; PushSend). The Firebase values are the
// public ones every app carries; sending is done by tiny-web, never by the app.
const PUSH_RELAY = "https://tiny-web.uk/api/push.php";
const PUSH_FIREBASE = JSON.stringify({ project: "tinysms-2929e", app: "1:36897486791:android:65271ea33d3c08b9da4be2", key: "AIzaSyAuXb7Q0K9qaLc1T2TIqkl8YgzRmXYzSbc", sender: "36897486791" });
function pushAsk(body) {
  return new Promise(done => {
    const text = JSON.stringify(Object.assign({ app: document.title || "", v: VML.linkPass || "" }, body));
    const read = t => { try { done(JSON.parse(t || "")); } catch (e) { done(null); } };
    if (DEV && DEV.fetch) { const id = String(++asked); waitingFor[id] = a => read(a); DEV.fetch(id, PUSH_RELAY, text); }
    else fetch(PUSH_RELAY, { method: "POST", body: text, headers: { "Content-Type": "text/plain;charset=UTF-8" } })
      .then(r => r.text()).then(read, () => done(null));
  });
}
// This copy of the app's push address (made the first time: a phone's carries its Firebase token, so it can be woken)
async function pushAddress(token) {
  const mine = { address: settings._push_address || "", secret: settings._push_secret || "" };
  if (mine.address && token === undefined) return mine;
  const d = await pushAsk({ action: "register", address: mine.address, secret: mine.secret, token: token || "" });
  if (!d || !d.ok) throw new Error((d && d.error) || "The push service couldn't be reached.");
  commands.SetSetting("_push_address", d.address); commands.SetSetting("_push_secret", d.secret);
  return { address: d.address, secret: d.secret };
}
async function pushHeard(kind, what) {
  try {
    if (kind === "token") { const me = await pushAddress(what); return run(onPush, ["address", me.address]); }
    if (kind !== "message") return run(onPush, [kind, what]);
    const me = await pushAddress();
    const d = await pushAsk({ action: "inbox", address: me.address, secret: me.secret });
    for (const m of (d && d.items) || []) run(onPush, ["message", m.text, m.from]);
  } catch (err) { run(onPush, ["", err.message]); }
}
const SIGN_IN = "https://tiny-web.uk/api/oauth.php";   // SignIn's relay (Google and GitHub)
const carriedText = {}, carriedWaiting = {};      // files the app carries (Carried): their text once read, and who is waiting
window.__vmlCarried = (name, text) => { carriedText[name] = String(text); (carriedWaiting[name] || []).forEach(f => f(carriedText[name], "")); delete carriedWaiting[name]; };
const waitingFor = {};                              // Fetch and SmsSend handlers, until their answer comes
window.vmlAway = () => {                                   // the app has left the screen: let go of the camera and its light
  stopFlash();
  if (watching) { const [handler] = watching.asked; stopWatching(); run(handler, ["error", "0", "Watching stopped while the app was away."]); }
  if (hearing) { const [handler] = hearing.asked; stopHearing(); run(handler, ["error", "0", "Listening stopped while the app was away."]); }
};
const lanWaiting = {};                                    // LanRequest and LanScan: id -> [handler, tag]
window.vmlFromPhone = (what, a = "", b = "") => {         // the phone app answering something that takes a while
  if (what === "java-error") return void console.error(`script error in ${a}: ${b}`);
  if (what.startsWith("lan:") || what.startsWith("scan:")) {
    const id = what.slice(what.indexOf(":") + 1), w = lanWaiting[id];
    delete lanWaiting[id];
    if (!w) return;
    if (what.startsWith("scan:")) return void run(w[0], [w[1], a, b]);
    const i = a.indexOf("\n"), j = i < 0 ? -1 : a.indexOf("\n", i + 1);
    return void run(w[0], [w[1], i < 0 ? a : a.slice(0, i), j < 0 ? "" : a.slice(i + 1, j), j < 0 ? "" : a.slice(j + 1), b]);
  }
  if (what === "listen" && heard) { const h = heard; heard = ""; run(h, [a, b]); }
  if (what === "bluetooth" && paired) { const h = paired; paired = ""; run(h, [a, b]); }
  if (what === "watching" && watched_) { const h = watched_; watched_ = ""; run(h, [a, b]); }
  if (what === "sms" && onSms) run(onSms, [a, b]);
  if (what === "push" && onPush && pushRelay) pushHeard(a, b);
  else if (what === "push" && onPush) run(onPush, [a, b]);
  if (what === "messages" && onMessages) run(onMessages, [a, b]);
  if (what === "sshtest" && onSshTest) {                  // "ok|<server key>|<what it reached>" or "error|<why>"
    const p = b.split("|"), ok = p[0] === "ok";
    run(onSshTest, [a, ok ? "ok" : "error", ok ? p.slice(2).join("|") : p.slice(1).join("|"), ok ? p[1] : ""]);
  }
  if (what === "phoneshare" && onPhoneShare) run(onPhoneShare, [a, b]);
  if (what === "sshdrive" && onSshDrive) { const i = b.indexOf("|"); run(onSshDrive, [a, i < 0 ? b : b.slice(0, i), i < 0 ? "" : b.slice(i + 1)]); }
  if (what.startsWith("fetch:") || what.startsWith("tv:") || what.startsWith("plug:") || what.startsWith("sms-sent:") || what.startsWith("contacts:") || what.startsWith("names:") || what.startsWith("number:") || what.startsWith("contact:")) {
    const id = what.slice(what.indexOf(":") + 1), h = waitingFor[id]; delete waitingFor[id];
    if (typeof h === "function") h(a, b); else if (h) run(h, [a, b]);
  }
  if (what === "flash") {
    if (resume) { const r = resume; resume = null; commands.WatchLight(...r); }
    if (flashed) { const h = flashed; flashed = ""; run(h, []); }
  }
};
// ---- QR codes, made here (the same as vml/qr.py: bytes, error correction M, versions 1 to 10)
const QR_VERSIONS = { 1: [26, 10, [[1, 16]]], 2: [44, 16, [[1, 28]]], 3: [70, 26, [[1, 44]]], 4: [100, 18, [[2, 32]]], 5: [134, 24, [[2, 43]]],
  6: [172, 16, [[4, 27]]], 7: [196, 18, [[4, 31]]], 8: [242, 22, [[2, 38], [2, 39]]], 9: [292, 22, [[3, 36], [2, 37]]], 10: [346, 26, [[4, 43], [1, 44]]] };
const QR_ALIGN = { 1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50] };
const QR_EXP = new Array(512).fill(0), QR_LOG = new Array(256).fill(0);
for (let i = 0, x = 1; i < 255; i++) { QR_EXP[i] = x; QR_LOG[x] = i; x <<= 1; if (x & 0x100) x ^= 0x11D; }
for (let i = 255; i < 512; i++) QR_EXP[i] = QR_EXP[i - 255];
const qrMul = (a, b) => a === 0 || b === 0 ? 0 : QR_EXP[QR_LOG[a] + QR_LOG[b]];
function qrEcc(data, count) {                                   // the Reed-Solomon codewords that follow a block of data
  let gen = [1];
  for (let i = 0; i < count; i++) { const nxt = new Array(gen.length + 1).fill(0); gen.forEach((g, j) => { nxt[j] ^= g; nxt[j + 1] ^= qrMul(g, QR_EXP[i]); }); gen = nxt; }
  const rest = data.concat(new Array(count).fill(0));
  for (let i = 0; i < data.length; i++) { const lead = rest[i]; if (lead) gen.forEach((g, j) => { rest[i + j] ^= qrMul(g, lead); }); }
  return rest.slice(data.length);
}
function qrBch(value, poly, bits) {                             // the remainder that protects the format information
  let reg = value << bits; const top = 32 - Math.clz32(poly);
  for (let shift = (32 - Math.clz32(reg)) - top; shift >= 0; shift--) if (reg >> (shift + top - 1) & 1) reg ^= poly << shift;
  return reg;
}
function qrPenalty(m) {
  const n = m.length; let score = 0;
  const lines = m.concat(m[0].map((_, x) => m.map(row => row[x])));
  for (const row of lines) {
    let run = 0, last = null;
    for (const cell of row) { if (cell === last) run++; else { if (run >= 5) score += run - 2; run = 1; last = cell; } }
    if (run >= 5) score += run - 2;
    const line = row.map(c => c ? "1" : "0").join("");
    score += 40 * (line.split("10111010000").length - 1 + line.split("00001011101").length - 1);
  }
  for (let y = 0; y < n - 1; y++) for (let x = 0; x < n - 1; x++) if (m[y][x] === m[y][x + 1] && m[y][x] === m[y + 1][x] && m[y][x] === m[y + 1][x + 1]) score += 3;
  const dark = Math.floor(m.reduce((a, row) => a + row.filter(Boolean).length, 0) * 100 / (n * n));
  return score + 10 * Math.floor(Math.abs(dark - 50) / 5);
}
const QR_MASKS = [(y, x) => (y + x) % 2 === 0, (y, x) => y % 2 === 0, (y, x) => x % 3 === 0, (y, x) => (y + x) % 3 === 0,
  (y, x) => (Math.floor(y / 2) + Math.floor(x / 3)) % 2 === 0, (y, x) => (y * x) % 2 + (y * x) % 3 === 0,
  (y, x) => ((y * x) % 2 + (y * x) % 3) % 2 === 0, (y, x) => ((y + x) % 2 + (y * x) % 3) % 2 === 0];
// text -> rows of true (dark) and false (light); null if it is too long
function qrMatrix(text) {
  const raw = [...new TextEncoder().encode(text)];
  const room = v => QR_VERSIONS[v][2].reduce((a, [k, size]) => a + k * size, 0);
  const version = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10].find(v => raw.length <= room(v) - (v >= 10 ? 3 : 2));
  if (!version) return null;
  const n = 17 + 4 * version, m = [], fixed = [];
  for (let y = 0; y < n; y++) { m.push(new Array(n).fill(false)); fixed.push(new Array(n).fill(false)); }
  const put = (y, x, dark) => { if (y >= 0 && y < n && x >= 0 && x < n) { m[y][x] = !!dark; fixed[y][x] = true; } };
  for (const [oy, ox] of [[0, 0], [0, n - 7], [n - 7, 0]])        // the three corner squares, with their margins
    for (let y = -1; y < 8; y++) for (let x = -1; x < 8; x++) {
      const inside = y >= 0 && y <= 6 && x >= 0 && x <= 6;
      put(oy + y, ox + x, inside && (y === 0 || y === 6 || x === 0 || x === 6 || (y >= 2 && y <= 4 && x >= 2 && x <= 4)));
    }
  for (const cy of QR_ALIGN[version]) for (const cx of QR_ALIGN[version]) {      // the small squares that keep a big code straight
    if (fixed[cy][cx]) continue;
    for (let y = -2; y < 3; y++) for (let x = -2; x < 3; x++) put(cy + y, cx + x, Math.max(Math.abs(y), Math.abs(x)) !== 1);
  }
  for (let i = 8; i < n - 8; i++) { if (!fixed[6][i]) put(6, i, i % 2 === 0); if (!fixed[i][6]) put(i, 6, i % 2 === 0); }
  put(n - 8, 8, true);
  for (let i = 0; i < 9; i++) for (const [y, x] of [[8, i], [i, 8], [8, n - 1 - i], [n - 1 - i, 8]]) if ((i < 8 || (y === 8 && x === 8)) && !fixed[y][x]) fixed[y][x] = true;
  if (version >= 7) {
    const info = (version << 12) | qrBch(version, 0x1F25, 12);
    for (let i = 0; i < 18; i++) { const bit = info >> i & 1; put(Math.floor(i / 3), n - 11 + i % 3, bit); put(n - 11 + i % 3, Math.floor(i / 3), bit); }
  }
  const [, ec, groups] = QR_VERSIONS[version], capacity = room(version);
  let bits = "0100" + raw.length.toString(2).padStart(version >= 10 ? 16 : 8, "0") + raw.map(b => b.toString(2).padStart(8, "0")).join("");
  bits += "0".repeat(Math.min(4, capacity * 8 - bits.length));
  bits += "0".repeat((8 - bits.length % 8) % 8);
  const data = [];
  for (let i = 0; i < bits.length; i += 8) data.push(parseInt(bits.slice(i, i + 8), 2));
  for (let i = 0; data.length < capacity; i++) data.push(i % 2 ? 0x11 : 0xEC);
  const blocks = []; let at = 0;
  for (const [k, size] of groups) for (let j = 0; j < k; j++) { const block = data.slice(at, at + size); at += size; blocks.push([block, qrEcc(block, ec)]); }
  const words = [];
  for (let i = 0; i < Math.max(...blocks.map(b => b[0].length)); i++) for (const b of blocks) if (i < b[0].length) words.push(b[0][i]);
  for (let i = 0; i < ec; i++) for (const b of blocks) words.push(b[1][i]);
  const stream = [];
  for (const w of words) for (let i = 0; i < 8; i++) stream.push(w >> (7 - i) & 1);
  const cells = []; at = 0;
  for (let x = n - 1, up = true; x > 0; x -= 2, up = !up) {       // the data, in two-wide columns from the right, snaking
    if (x === 6) x--;
    for (let k = 0; k < n; k++) { const y = up ? n - 1 - k : k;
      for (const xx of [x, x - 1]) if (!fixed[y][xx]) { m[y][xx] = at < stream.length ? !!stream[at] : false; at++; cells.push([y, xx]); } }
  }
  let best = null;
  QR_MASKS.forEach((test, mask) => {
    const trial = m.map(row => row.slice());
    for (const [y, xx] of cells) if (test(y, xx)) trial[y][xx] = !trial[y][xx];
    const fmt = ((mask << 10) | qrBch(mask, 0x537, 10)) ^ 0x5412;
    for (let i = 0; i < 15; i++) {
      const bit = !!(fmt >> (14 - i) & 1);
      if (i < 6) trial[8][i] = bit; else if (i === 6) trial[8][7] = bit; else if (i === 7) trial[8][8] = bit; else if (i === 8) trial[7][8] = bit; else trial[14 - i][8] = bit;
      if (i < 7) trial[n - 1 - i][8] = bit; else trial[8][n - 15 + i] = bit;
    }
    trial[n - 8][8] = true;
    const score = qrPenalty(trial);
    if (!best || score < best[0]) best = [score, trial];
  });
  return best[1];
}
// ---- Link (the same as vml/link.py does on a computer: see there for how a message is put together)
let link = null;
// a code may arrive inside an address (what a QR code made with LinkAddress says)
const linkCodeIn = text => { const m = /VL1[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])/.exec(String(text)); return m ? m[0] : String(text).trim(); };
// opened with a link's code after the # : kept for LinkInvite, and taken out of the address so it isn't left on show
let linkInvite = "";
try {
  const m = /VL1[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])/.exec(decodeURIComponent(location.hash));
  if (m) { linkInvite = m[0]; history.replaceState(null, "", location.pathname + location.search); }
} catch (err) {}
const linkBytes = t => new TextEncoder().encode(t);
async function linkKeys(secret) {
  const base = await crypto.subtle.importKey("raw", secret, "HKDF", false, ["deriveBits", "deriveKey"]);
  const how = info => ({ name: "HKDF", hash: "SHA-256", salt: linkBytes("visualised-link-v1"), info: linkBytes(info) });
  const channel = [...new Uint8Array(await crypto.subtle.deriveBits(how("channel"), base, 128))].map(b => b.toString(16).padStart(2, "0")).join("");
  return [channel, await crypto.subtle.deriveKey(how("key"), base, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"])];
}
// Pairing by pressing together (vml/link.py says how, and why three words are enough). The same words, in the same order.
const LINK_WORDS = ("apple arrow badge baker beach berry bison blade bread brick bridge broom brush bucket butter button cabin camel " +
  "candle canoe carpet carrot castle chair chalk cheese cherry circus clock cloud clover coast cobra comet coral " +
  "cotton cradle crane crayon cricket crown daisy dancer desert diamond dinner dolphin donkey dragon drum eagle " +
  "elbow engine falcon farmer feather fence ferry fiddle finger forest fossil fountain fox garden garlic ginger " +
  "giraffe glove goblin goose grape guitar hammer harbour hazel hedge helmet heron honey hornet house island ivory " +
  "jacket jelly jigsaw jungle kettle kitten ladder lagoon lantern lemon lentil lilac lizard lobster locket magnet " +
  "mango maple marble market meadow melon mirror monkey moon mountain muffin mustard napkin needle nettle noodle " +
  "nutmeg oak ocean olive onion orange orchid otter owl oyster paddle panda parrot pasta peach pebble pencil pepper " +
  "piano pickle pigeon pillow pirate planet plum pocket pony poppy potato puddle puffin pumpkin puppet quilt rabbit " +
  "radio raven ribbon river robin rocket saddle sailor salmon sandal satin scarf shadow shell shovel silver skate " +
  "sled snail sofa spider spoon sprout squid stable statue stone storm sugar summer sunset swan table teapot " +
  "thimble thunder ticket tiger timber toast tomato torch tower tractor trumpet tulip tunnel turkey turtle umbrella " +
  "valley velvet violin wagon walnut walrus water whale wheat whistle willow window winter wizard wolf yogurt zebra " +
  "anchor acorn badger banjo basket beetle biscuit blanket bottle cactus candy copper dagger emerald flute gravel " +
  "hamster igloo jaguar kayak koala lemur mitten nugget ostrich parsnip quiver radish sparrow tadpole unicorn " +
  "vulture waffle yacht zipper pelican compass lighthouse").split(" ");
const linkTold = text => Object.assign(new Error(text), { told: true });
async function linkAsk(url, body) {
  let r, answer;
  try {
    r = await fetch(url, body === undefined ? { cache: "no-store" } : { method: "POST", headers: { "Content-Type": "text/plain" }, body: JSON.stringify(body) });
    answer = await r.json().catch(() => ({}));
  } catch (err) { throw linkTold("The relay couldn't be reached."); }
  if (!r.ok || !answer.ok) throw linkTold(answer.error ? `The relay refused that: ${answer.error}.` : "The relay couldn't be reached.");
  return answer;
}
async function linkPair(mine) {
  const hex = b => [...new Uint8Array(b)].map(x => x.toString(16).padStart(2, "0")).join("");
  const url64 = b => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const pair = await crypto.subtle.generateKey({ name: "ECDH", namedCurve: "P-256" }, false, ["deriveBits"]);
  const pub = new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey));
  const promise = hex(await crypto.subtle.digest("SHA-256", pub));
  const me = String((await linkAsk(`${mine.relay}?p=go`, { c: promise })).id);
  const nobody = "Nobody else pressed in time. Press together, within a few seconds of each other.";
  let shown = false;
  for (const end = Date.now() + 40000; !mine.closed && Date.now() < end;) {
    const answer = await linkAsk(`${mine.relay}?p=wait&id=${me}`);
    if (answer.state === "busy") throw linkTold("Someone else was pairing at the same moment. Press together again.");
    if (answer.state === "gone") throw linkTold(nobody);
    if (answer.state === "paired") {
      const theirs = String(answer.c || "");
      if (theirs.length !== 64 || theirs === promise) throw linkTold("The pairing went wrong. Press together again.");
      if (!shown) { await linkAsk(`${mine.relay}?p=key&id=${me}`, { k: url64(pub) }); shown = true; }      // we hold their promise: now ours may be seen
      if (answer.k) {
        const meddled = linkTold("The pairing was interfered with. Don't go on.");
        let raw, shared;
        try { raw = Uint8Array.from(atob(String(answer.k).replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0)); } catch (err) { throw meddled; }
        if (hex(await crypto.subtle.digest("SHA-256", raw)) !== theirs) throw meddled;
        try {
          const key = await crypto.subtle.importKey("raw", raw, { name: "ECDH", namedCurve: "P-256" }, false, []);
          shared = await crypto.subtle.deriveBits({ name: "ECDH", public: key }, pair.privateKey, 256);
        } catch (err) { throw meddled; }
        let low = pub, high = raw;
        for (let i = 0; i < pub.length; i++) if (pub[i] !== raw[i]) { if (pub[i] > raw[i]) { low = raw; high = pub; } break; }
        const info = new Uint8Array(low.length + high.length); info.set(low); info.set(high, low.length);
        const base = await crypto.subtle.importKey("raw", shared, "HKDF", false, ["deriveBits"]);
        const out = new Uint8Array(await crypto.subtle.deriveBits({ name: "HKDF", hash: "SHA-256", salt: linkBytes("visualised-link-pair-v1"), info }, base, 280));
        mine.code = "VL1" + url64(out.subarray(0, 32));
        return [...out.subarray(32)].map(b => LINK_WORDS[b]).join(" ");
      }
    }
    await new Promise(done => setTimeout(done, 400));
  }
  throw linkTold(nobody);
}
async function linkCall(mine, query, body) {
  if (body !== undefined && VML.linkPass) query += "&v=" + encodeURIComponent(VML.linkPass);      // its maker's pass: the link is carried in full
  const r = await fetch(`${mine.relay}?c=${mine.channel}${query}`, body === undefined ? { cache: "no-store" }
    : { method: "POST", headers: { "Content-Type": "text/plain" }, body: JSON.stringify(body) });      // (text/plain: no asking first)
  const answer = await r.json().catch(() => ({}));
  if (!r.ok || !answer.ok) throw new Error(answer.error ? `The relay refused that: ${answer.error}.` : "The relay couldn't be reached.");
  return answer;
}
async function linkPost(mine, kind, text = "") {
  const iv = crypto.getRandomValues(new Uint8Array(12)), plain = linkBytes(JSON.stringify({ k: kind, t: text, n: ++mine.count }));
  const sealed = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: linkBytes(mine.channel + mine.sender) }, mine.key, plain));
  const all = new Uint8Array(12 + sealed.length); all.set(iv); all.set(sealed, 12);
  let bin = ""; for (let i = 0; i < all.length; i += 0x8000) bin += String.fromCharCode.apply(null, all.subarray(i, i + 0x8000));
  const body = btoa(bin);
  if (body.length > 24000) throw new Error("That is too much for one message (about 17,000 characters is the most).");
  await linkCall(mine, "", { s: mine.sender, b: body });
  mine.active = Date.now();
}
async function linkTake(mine, sender, body) {
  if (sender === mine.sender) return;
  let m;
  try {
    const raw = Uint8Array.from(atob(body), c => c.charCodeAt(0));
    m = JSON.parse(new TextDecoder().decode(await crypto.subtle.decrypt({ name: "AES-GCM", iv: raw.subarray(0, 12), additionalData: linkBytes(mine.channel + sender) }, mine.key, raw.subarray(12))));
  } catch (err) { return; }                       // not ours to read: someone else's noise on the channel
  const count = Number(m.n) || 0;
  if (count <= (mine.seen[sender] || 0)) return;  // an old one, played back
  const isNew = !(sender in mine.seen);
  mine.seen[sender] = count; mine.active = Date.now();
  if (m.k === "hello") { mine.tell("joined"); linkPost(mine, "ack").catch(() => {}); }
  else if (m.k === "ack") { if (isNew) mine.tell("joined"); }
  else if (m.k === "msg") mine.tell("message", String(m.t ?? ""));
  else if (m.k === "bye") { delete mine.seen[sender]; mine.tell("left"); }
}
// Where messages are pushed from, the moment the relay has them (so a link needn't keep asking).
function linkPushUrl(mine) {
  return window.VML_LINK_PUSH || (mine.relay === "https://visualised.io/link/" ? "https://vml.onl/link/push" : mine.relay + "push");
}
// Hold a connection open for pushed messages. While it is up, asking the relay is only a slow safety net; when it
// can't be had (an old browser, a network that won't allow it, the push service away) the link asks as before.
function linkPush(mine) {
  if (mine.closed || !window.EventSource || mine.push) return;
  let es;
  try { es = mine.push = new EventSource(`${linkPushUrl(mine)}?c=${mine.channel}`); } catch (err) { mine.push = null; return; }
  es.onopen = () => {
    mine.pushing = true;
    if (!mine.polling) { clearTimeout(mine.timer); linkPoll(mine); }      // catch up on what came while connecting
  };
  es.onmessage = ev => {
    let m;
    try { m = JSON.parse(ev.data); } catch (err) { return; }
    mine.pending.push(m);
    if (!mine.polling) linkFlush(mine);
  };
  es.onerror = () => {
    mine.pushing = false;
    if (es.readyState === 2) {                                           // given up (it retries by itself otherwise)
      if (mine.push === es) mine.push = null;
      if (!mine.closed) setTimeout(() => linkPush(mine), 30000);
      if (!mine.polling) { clearTimeout(mine.timer); linkPoll(mine); }   // and back to asking at the usual pace
    }
  };
}
// Pushed messages, in order, each once: anything already had by asking is left out.
function linkFlush(mine) {
  mine.takes = mine.takes.then(async () => {
    const list = mine.pending.splice(0).sort((a, b) => (Number(a.q) || 0) - (Number(b.q) || 0));
    for (const m of list) {
      const q = Number(m.q) || 0;
      if (q <= mine.since || mine.closed) continue;
      mine.since = q;
      await linkTake(mine, String(m.s || ""), String(m.b || ""));
    }
  }).catch(() => {});
  return mine.takes;
}
// ---- styles: Class (shared @Style blocks) and Style (CSS for one control), changed at run time (vml/styles.py)
const STYLE_STATES = { hover: "hover", pressed: "pressed", active: "pressed", focus: "focus", disabled: "disabled", checked: "checked" };
const STYLE_WEB = { hover: ":hover", pressed: ":active", focus: ":focus-within", disabled: ":disabled", checked: ":has(input:checked)" };
function parseCss(text) {
  text = String(text || "").replace(/\/\*[\s\S]*?\*\//g, "");
  const sheet = {};
  const add = (state, body) => {
    let depth = 0, cur = "";
    const parts = [];
    for (const ch of body) { if (ch === "(") depth++; else if (ch === ")") depth = Math.max(0, depth - 1); if (ch === ";" && !depth) { parts.push(cur); cur = ""; } else cur += ch; }
    parts.push(cur);
    for (const d of parts) {
      const i = d.indexOf(":"); if (i < 0) continue;
      const p = d.slice(0, i).trim().toLowerCase(), v = d.slice(i + 1).trim();
      if (p && v && /^-?[a-z][a-z0-9-]*$/.test(p)) (sheet[state] = sheet[state] || []).push([p, v]);
    }
  };
  let base = "", pos = 0, m;
  const re = /:([a-zA-Z-]+)\s*\{([^}]*)\}/g;
  while ((m = re.exec(text))) { base += text.slice(pos, m.index) + ";"; pos = re.lastIndex; const st = STYLE_STATES[m[1].toLowerCase()]; if (st) add(st, m[2]); }
  add("", base + text.slice(pos));
  return sheet;
}
// Shadow=0..10 and ShadowColour, as vml/styles.py shadow_level() makes them
function rgbOf(v) {
  let t = String(v || "").trim().replace(/^#/, "");
  if (t.length === 8) t = t.slice(2);
  if (t.length === 3) t = t.split("").map(c => c + c).join("");
  const named = { black: [0, 0, 0], white: [255, 255, 255], red: [255, 0, 0], blue: [0, 0, 255], green: [0, 128, 0], gray: [128, 128, 128], grey: [128, 128, 128], purple: [128, 0, 128], orange: [255, 165, 0] };
  return /^[0-9a-f]{6}$/i.test(t) ? [0, 2, 4].map(i => parseInt(t.slice(i, i + 2), 16)) : (named[t.toLowerCase()] || null);
}
function shadowCss(level, tint, kind, base) {
  const n = Math.max(0, Math.min(10, Math.round(Number(level) || 0)));
  if (!n) return "";
  kind = String(kind || "Soft").toLowerCase();
  if (kind === "3d") { const c = rgbOf(tint) || (rgbOf(base) || [120, 120, 120]).map(v => Math.floor(v * 0.62)); return `0 ${n}px 0 rgb(${c.join(",")})`; }
  if (kind === "glow") { const c = rgbOf(tint) || rgbOf(base) || [99, 102, 241]; return `0 0 ${Math.round(n * 3.2)}px rgba(${c.join(",")},${(0.35 + n * 0.04).toFixed(2)})`; }
  const rgb = rgbOf(tint) || [0, 0, 0];
  const tinted = rgb.some(v => v);
  const alpha = (tinted ? 0.18 : 0.10) + n * (tinted ? 0.03 : 0.017);
  return `0 ${Math.round(n * 1.6)}px ${Math.round(n * 3.6)}px rgba(${rgb.join(",")},${alpha.toFixed(2)})`;
}
function gradientCss(e) {
  const way = { down: "to bottom", right: "to right", diagonal: "135deg", up: "to top", left: "to left" }[String(e.dataset.gradientdirection || "Down").toLowerCase()] || "to bottom";
  return e.dataset.gbase && e.dataset.gradientto ? `linear-gradient(${way}, ${e.dataset.gbase}, ${e.dataset.gradientto})` : "";
}
function mergedStyle(e) {
  const merged = {};
  const hover = [["background", e.dataset.hoverbackground], ["color", e.dataset.hoverforeground]].filter(([, v]) => v);
  const sheets = [hover.length ? { hover } : {}].concat(String(e.dataset.class || "").split(/[\s,]+/).filter(Boolean).map(c => (VML.styles || {})[c]).concat([parseCss(e.dataset.style)]));
  for (const sh of sheets) for (const [state, decls] of Object.entries(sh || {})) for (const [p, v] of decls) { (merged[state] = merged[state] || {}); delete merged[state][p]; merged[state][p] = v; }
  return merged;
}
function restyle(e, prop, value) {
  if (e._styled === undefined) e._styled = Object.keys(mergedStyle(e)[""] || {});     // (what the page was written with)
  if (prop === "Class") e.dataset.class = value; else if (prop === "Style") e.dataset.style = value;
  const merged = mergedStyle(e);
  for (const p of e._styled) e.style.removeProperty(p);                   // what the last Class/Style set, gone
  e._styled = Object.keys(merged[""] || {});
  for (const [p, v] of Object.entries(merged[""] || {})) e.style.setProperty(p, v);
  let tag = document.getElementById("vs_" + e.id);
  if (!tag) { tag = document.createElement("style"); tag.id = "vs_" + e.id; document.head.appendChild(tag); }
  tag.textContent = Object.entries(merged).filter(([s]) => s && STYLE_WEB[s])
    .map(([s, d]) => `#${e.id}${STYLE_WEB[s]}{${Object.entries(d).map(([p, v]) => `${p}:${v} !important`).join(";")}}`).join("\n");
}
async function linkPoll(mine) {
  if (mine.closed || mine.polling) return;
  mine.polling = true;                          // (pushed messages wait meanwhile, so nothing is taken out of order)
  try {
    await mine.takes;
    const answer = await linkCall(mine, `&since=${mine.since}`);
    mine.failing = 0;
    for (const m of answer.m || []) {
      const q = Number(m.q) || 0;
      if (q <= mine.since) continue;
      mine.since = q;
      await linkTake(mine, String(m.s || ""), String(m.b || ""));
    }
    if (Number(answer.seq) < mine.since) mine.since = Number(answer.seq) || 0;      // (the relay began again)
  } catch (err) {
    if (++mine.failing === 5) mine.tell("error", "The relay can't be reached. It will keep trying.");
  }
  mine.polling = false;
  linkFlush(mine);
  if (mine.closed) return;
  const quiet = Date.now() - mine.active;
  mine.timer = setTimeout(() => linkPoll(mine), mine.failing ? Math.min(30000, 2000 * mine.failing) : mine.pushing ? 30000
    : quiet < 15000 ? 400 : quiet < 120000 ? 1500 : quiet < 600000 ? 5000 : quiet < 3600000 ? 15000 : 60000);      // (unused, it asks less and less often)
}
function stopFlash() {
  if (!flashing) return;
  clearTimeout(flashing.timer);
  if (flashing.box) flashing.box.remove();
  if (flashing.lamp) setLamp(flashing.lamp, false);
  flashing = null;
}
// The light beside the camera, when the camera is watching and the browser lets a page switch it: then a phone
// can signal and watch at once (try it at a mirror). null when it can't.
function cameraLamp() {
  const track = watching && watching.stream && watching.stream.getVideoTracks()[0];
  try { return track && track.getCapabilities && track.getCapabilities().torch ? track : null; } catch (err) { return null; }
}
function setLamp(track, on) {
  const asked = performance.now();
  try { track.applyConstraints({ advanced: [{ torch: on }] }).then(() => { seen.lamp.push(Math.round(performance.now() - asked)); if (seen.lamp.length > 400) seen.lamp.shift(); }).catch(() => { seen.refused++; }); } catch (err) { seen.refused++; }
}
// What watching has been like, for LightReport: how evenly the camera's pictures came, and how long its light took to switch.
const seen = { gaps: [], lamp: [], refused: 0, last: 0, levels: [] };
// For whoever is tuning the reading of lights (set window.VML_RECORD before watching): the last minute of what
// the camera saw, square by square, kept and saved as a file when watching stops, to be played back at a desk.
const taped = [];
function record(time, finder) {
  taped.push({ t: time, cols: finder.cols, rows: finder.rows, now: finder.now.slice() });
  if (taped.length > 1800) taped.shift();
}
function saveRecording() {
  if (!taped.length) return;
  const first = taped[0], bytes = new Uint8Array(taped.length * first.now.length);
  taped.forEach((f, i) => bytes.set(f.now, i * first.now.length));
  let text = ""; for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  const file = JSON.stringify({ what: "vml-light-recording", cols: first.cols, rows: first.rows, times: taped.map(f => Math.round(f.t * 10) / 10),
    agent: navigator.userAgent, settings: (() => { try { return watching.stream.getVideoTracks()[0].getSettings(); } catch (err) { return null; } })(), camera: watching && watching.video ? watching.video.videoWidth + "x" + watching.video.videoHeight : "", squares: btoa(text) });
  taped.length = 0;
  commands.SaveFile("light-recording.json", file);
}
function stopWatching() {
  if (!watching) return;
  if (window.VML_RECORD) saveRecording();
  clearInterval(watching.timer);
  if (watching.stream) watching.stream.getTracks().forEach(t => t.stop());
  watching.video.remove();
  if (watching.ring) watching.ring.remove();
  watching = null;
}
// Finds the thing that is flashing in the camera's picture, wherever in the picture it is, and says how bright it
// is now. It looks for what CHANGES, not for what is bright: a street lamp is brighter than a distant torch, but
// only the torch goes on and off.
//
// The picture is cut into small squares, each as bright as its brightest dot (a far light is one dot). A hand is
// never still, so a steady lamp wanders from square to square and would seem to flash in each. So a square
// counts as lit when it is bright itself, but as dark only when its whole neighbourhood is dark: the lamp,
// always somewhere in the neighbourhood, never goes dark, while a torch really does. Each square remembers its
// darkest and brightest lately and how often it has flipped between lit and dark; those that flip most strongly
// are the signal.
class BlinkFinder {
  constructor(width, height, cell = 8, reach = 2) {
    this.w = width; this.h = height; this.cell = cell; this.reach = reach;
    this.cols = Math.ceil(width / cell); this.rows = Math.ceil(height / cell);
    const n = this.cols * this.rows;
    this.now = new Uint8Array(n); this.across = new Uint8Array(n); this.wide = new Uint8Array(n);
    this.lo = new Float32Array(n); this.hi = new Float32Array(n); this.up = new Uint8Array(n); this.flips = new Float32Array(n);
    this.at = -1; this.last = null; this.where = null;
    this.past = [];            // the last few seconds, to read back how a light began once it has been found
    this.moved = false;        // true for the one picture in which a light is found, or a different one taken up
    this.cells = [];           // the squares flashing with the light
  }
  // lum: how bright each dot of the picture is (0 to 255), row by row. time: milliseconds.
  feed(lum, time) {
    const { w, h, cell, cols, now } = this;
    now.fill(0);
    for (let y = 0; y < h; y++) {
      const row = ((y / cell) | 0) * cols, line = y * w;
      for (let x = 0; x < w; x++) { const v = lum[line + x], i = row + ((x / cell) | 0); if (v > now[i]) now[i] = v; }
    }
    return this.squares(time);
  }
  // The same, from the squares themselves (this.now already filled in): each as bright as its brightest dot.
  squares(time) {
    const { reach, cols, rows, now, across, wide, lo, hi, up, flips } = this;
    for (let y = 0; y < rows; y++) for (let x = 0; x < cols; x++) {            // the brightest of the neighbourhood: across, then down
      let m = 0;
      for (let k = Math.max(0, x - reach); k <= Math.min(cols - 1, x + reach); k++) m = Math.max(m, now[y * cols + k]);
      across[y * cols + x] = m;
    }
    for (let y = 0; y < rows; y++) for (let x = 0; x < cols; x++) {
      let m = 0;
      for (let k = Math.max(0, y - reach); k <= Math.min(rows - 1, y + reach); k++) m = Math.max(m, across[k * cols + x]);
      wide[y * cols + x] = m;
    }
    this.moved = false;
    this.past.push({ t: time, wide: wide.slice() });
    while (this.past.length > 600 || time - this.past[0].t > 6000) this.past.shift();
    const first = this.last === null, passed = first ? 0 : Math.max(0, time - this.last) / 1000;
    this.last = time;
    const drift = 40 * passed, fade = Math.pow(0.5, passed / 3);      // a change is forgotten in a few seconds
    let best = -1, bestScore = 0;
    for (let i = 0; i < wide.length; i++) {
      const own = now[i], around = wide[i];
      if (first) { lo[i] = around; hi[i] = own; continue; }
      lo[i] = Math.min(around, lo[i] + drift); hi[i] = Math.max(own, hi[i] - drift);
      const range = hi[i] - lo[i];
      flips[i] *= fade;
      if (range >= 30) {
        if (!up[i] && own > lo[i] + range * 0.6) { up[i] = 1; flips[i] += 1; }
        else if (up[i] && around < lo[i] + range * 0.4) { up[i] = 0; flips[i] += 1; }
      }
      const score = range * Math.min(flips[i], 6);
      if (score > bestScore) { bestScore = score; best = i; }
    }
    const score = i => (hi[i] - lo[i]) * Math.min(flips[i], 6);
    // A hand is never still, so the light wanders: each time, move to the strongest square close by.
    const close = i => { const out = [], cx = i % cols, cy = (i / cols) | 0;
      for (let y = Math.max(0, cy - 3); y <= Math.min(rows - 1, cy + 3); y++) for (let x = Math.max(0, cx - 3); x <= Math.min(cols - 1, cx + 3); x++) out.push(y * cols + x);
      return out; };
    if (this.at >= 0) { let top = this.at; for (const i of close(this.at)) if (score(i) > score(top)) top = i; this.at = top; }
    const mine = this.at < 0 ? 0 : score(this.at);
    // A light is taken up once it has flashed a few times, strongly; and left for another only if that one is
    // somewhere else and flashing half as strongly again.
    if (best >= 0 && bestScore >= 240 && hi[best] - lo[best] >= 50
        && (this.at < 0 || (bestScore > mine * 1.5 && !close(this.at).includes(best)))) { this.at = best; this.moved = true; }
    else if (this.at >= 0 && mine < 80) this.at = -1;
    if (this.at < 0) { this.where = null; this.cells = []; return 0; }
    // Every square within reach of the light flashes with it: the light is in the middle of them.
    const near = score(this.at) * 0.6;
    this.cells = close(this.at).filter(i => score(i) >= near);
    let sx = 0, sy = 0;
    for (const i of this.cells) { sx += i % cols; sy += (i / cols) | 0; }
    this.where = { x: (sx / this.cells.length + 0.5) / cols, y: (sy / this.cells.length + 0.5) / rows };
    return this.level(wide);
  }
  // How lit the light is, 0 to 255: each of its squares measured against its own darkest and brightest, and the
  // middle one taken, so a square that has wandered off the light doesn't spoil the reading.
  level(wide) {
    const { lo, hi } = this, v = this.cells.map(i => (wide[i] - lo[i]) / Math.max(1, hi[i] - lo[i])).sort((a, b) => a - b);
    return v.length ? 255 * Math.max(0, Math.min(1, v[v.length >> 1])) : 0;
  }
  // What the light just found was doing before it was found, as [time, level] pairs: back to the last time it
  // was dark for a good second, because a message starts from darkness.
  history() {
    const all = this.past.map(p => [p.t, this.level(p.wide)]);
    let start = 0, dark = -1;
    all.forEach(([t, l], k) => { if (l < 100) { if (dark < 0) dark = k; if (t - all[dark][0] >= 1000) start = k; } else dark = -1; });
    return all.slice(start);
  }
  // Where in the picture the signal is (0 to 1 across and down), or null when nothing is flashing.
  get spot() { return this.where; }
}
// The two together: pictures in, and out comes "new" (a light has been found: what was reported before was
// something else, and how this one began follows at once), then "on" and "off" with how long the state before lasted.
class LightWatcher {
  constructor(width, height, report) { this.finder = new BlinkFinder(width, height); this.report = report; this.reader = new LightReader(report); }
  feed(lum, time) { this.finder.feed(lum, time); return this.seen(time); }
  squares(time) { this.finder.squares(time); return this.seen(time); }       // (when the finder's squares are filled in already)
  seen(time) {
    const f = this.finder, level = f.spot ? f.level(f.wide) : 0;
    if (f.moved) {
      this.report("new", 0);
      this.reader = new LightReader(this.report);
      for (const [t, l] of f.history().slice(0, -1)) this.reader.feed(l, t);
    }
    if (f.spot) this.reader.feed(level, time);
    return level;
  }
}
// Turns a run of brightness readings into "it went on" and "it went off", each with how long the state before
// lasted. What counts as bright is learned from what it sees: the darkest and brightest readings lately, each
// drifting slowly back toward the present, so a change of scene is forgotten in a minute and a steady scene
// (however bright) is never a signal.
class LightReader {
  constructor(report) { this.report = report; this.lo = null; this.hi = null; this.on = false; this.since = 0; this.last = 0; }
  feed(level, now) {
    if (this.lo === null) { this.lo = this.hi = level; this.since = this.last = now; return; }
    const drift = 4 * (now - this.last) / 1000;
    this.last = now;
    this.lo = Math.min(level, this.lo + drift);
    this.hi = Math.max(level, this.hi - drift);
    const range = this.hi - this.lo;
    if (range < 20) return;                                    // nothing is flashing: only the camera's own flicker
    const state = this.on ? level > this.lo + range * 0.4 : level > this.lo + range * 0.6;
    if (state === this.on) return;
    this.on = state;
    this.report(state ? "on" : "off", now - this.since);
    this.since = now;
  }
}
let awake = null;
function photo(image, handler, camera) {
  const pick = document.createElement("input");
  pick.type = "file"; pick.accept = "image/*";
  if (camera) pick.setAttribute("capture", "environment");
  pick.onchange = () => {
    const file = pick.files && pick.files[0];
    if (!file) return;
    const url = URL.createObjectURL(file), img = new Image();
    img.onload = () => {                          // a phone's photo is huge: 1600 across is plenty for a form, and small enough to keep
      const k = Math.min(1, 1600 / Math.max(img.naturalWidth, img.naturalHeight)), c = document.createElement("canvas");
      c.width = Math.round(img.naturalWidth * k); c.height = Math.round(img.naturalHeight * k);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(url);
      commands.SetProperty(image, "Source", c.toDataURL("image/jpeg", 0.85));
      if (handler) run(handler, [image]);
    };
    img.onerror = () => URL.revokeObjectURL(url);
    img.src = url;
  };
  pick.click();
  return "";
}
// A page being previewed from the designer, opened in a phone's browser, offers to open in the app instead.
function offerApp() {
  if (window.VML_PREVIEW && location.protocol !== "file:")      // tell the designer how much room this phone really has
    fetch(`/_size?w=${window.innerWidth}&h=${window.innerHeight}&app=${DEV ? 1 : 0}`).catch(() => {});
  if (!window.VML_PREVIEW || DEV || !/Android/.test(navigator.userAgent) || document.getElementById("vml_offer")) return;
  const b = document.createElement("div");
  b.id = "vml_offer";
  b.style.cssText = "position:fixed;left:8px;right:8px;bottom:8px;z-index:99999;display:flex;align-items:center;gap:8px;padding:10px 12px;border-radius:10px;background:#111827;color:#fff;font:14px system-ui,sans-serif;box-shadow:0 4px 16px rgba(0,0,0,.35)";
  const a = document.createElement("a");
  a.href = "visualised://" + location.host + "/";
  a.textContent = "Open in the Visualised app";
  a.style.cssText = "flex:1;color:#fff;font-weight:600;text-decoration:none";
  const get = document.createElement("a");                    // for someone who hasn't the app yet
  get.href = "https://visualised.io/#download";
  get.textContent = "Get the app";
  get.style.cssText = "color:#93C5FD;text-decoration:none;white-space:nowrap";
  const x = document.createElement("span");
  x.textContent = "×"; x.style.cssText = "padding:0 6px;font-size:20px;cursor:pointer";
  x.onclick = () => b.remove();
  b.append(a, get, x);
  document.body.appendChild(b);
}
function Vml(cmd, ...args) {
  args = args.map(a => a == null ? "" : String(a));
  const f = commands[cmd];
  if (!f) { console.warn(`Vml("${cmd}") isn't available in the browser`); return ""; }
  try { const r = f(...args); return r == null ? "" : String(r); }
  catch (err) { console.error(`Vml("${cmd}")`, err); return ""; }
}

window.vml = { Vml, settings, LightReader, BlinkFinder, LightWatcher, qrMatrix };                 // handy in the browser console: vml.Vml("GetProperty", "txtName", "Text")

let fns = null;
function luaFunction(name) {                    // a function one of the project's modules defined
  if (!lua || !/^[A-Za-z_]\w*$/.test(name)) return null;
  try { const f = lua.global.get(name); return typeof f === "function" ? f : null; } catch (err) { return null; }
}
function run(name, args = []) {
  const s = VML.scripts[name];
  if (!s) {
    const f = luaFunction(name);
    if (!f) { console.warn("no script called", name); return ""; }
    try { const r = f(...args); return r == null ? "" : String(r); }
    catch (err) { console.error(`script error in ${name}:`, err); return ""; }
  }
  if (s.interp === "java") {                    // Java, as it is: the phone app reads it (BeanShell); nowhere else can
    if (DEV && DEV.javaScript) return String(DEV.javaScript(name, s.code, JSON.stringify(args.map(a => String(a)))) || "");
    console.warn(`${name} is a Java script: that runs in the phone app`); return "";
  }
  if (s.interp !== "lua") { console.warn(`${name} is a ${s.interp} script: that runs on the desktop, not in a browser`); return ""; }
  if (!fns) return "";
  try { const r = fns.get(name)(...args); return r == null ? "" : String(r); }
  catch (err) { console.error(`script error in ${name}:`, err); return ""; }
}

function handle(handler, name, details = {}) {
  for (const [k, v] of Object.entries(details)) settings[k] = String(v);
  settings.event_control = name;
  if (VML.scripts[handler] || luaFunction(handler)) return run(handler, [name]);
  let m = handler.match(/^\s*(\w+)\s*\((.*)\)\s*$/);
  if (m && (VML.scripts[m[1]] || luaFunction(m[1]))) return run(m[1], m[2].split(",").map(s => s.trim().replace(/^['"]|['"]$/g, "")).filter(Boolean));
  m = handler.match(/^\s*(\w+)\s+(.+)$/);
  if (m && commands[m[1]] && !handler.includes("(")) return Vml(m[1], ...m[2].split(/\s+/));
  if (commands[handler]) return Vml(handler);
  if (lua) lua.doString(handler).catch(err => console.error(`handler error (${name}):`, err));
}

const KEYS = { " ": "Space", ArrowUp: "Up", ArrowDown: "Down", ArrowLeft: "Left", ArrowRight: "Right", Esc: "Escape" };
function keyDetails(e) {
  const mods = [e.ctrlKey && "Ctrl", e.shiftKey && "Shift", e.altKey && "Alt", e.metaKey && "Meta"].filter(Boolean).join("+");
  const key = KEYS[e.key] || (e.key.length === 1 ? e.key.toUpperCase() : e.key);
  return { event_key: key, event_key_text: e.key.length === 1 ? e.key : "", event_modifiers: mods, event_repeat: e.repeat ? "true" : "false" };
}
function pointer(e, target) {
  const r = target.getBoundingClientRect();
  return { event_x: Math.round((e.clientX - r.left) / SCALE), event_y: Math.round((e.clientY - r.top) / SCALE), mouse_button: ["Left", "Middle", "Right"][e.button] || "Left" };
}
// a progress bar is drawn from its data- attributes
function drawBar(e) {
  const d = e.dataset, lo = Number(d.min), hi = Number(d.max);
  let f = hi > lo ? Math.max(0, Math.min(1, (Number(d.value) - lo) / (hi - lo))) : 0;
  const bar = e.querySelector("i"), text = e.querySelector("b"), up = d.upright === "True";
  if (d.style === "blocks") {                              // whole blocks only, as on the desktop
    const across = up ? e.clientWidth : e.clientHeight, along = up ? e.clientHeight : e.clientWidth;
    const blk = Math.max(6, Math.round(across * 0.6)), n = Math.max(1, Math.floor((along + 2) / (blk + 2)));
    e.style.setProperty("--blk", blk + "px");
    f = along ? Math.round(f * n) * (blk + 2) / along : 0;
  }
  if (d.busy !== "True") { bar.style[up ? "height" : "width"] = (Math.min(1, f) * 100) + "%"; bar.style.left = ""; }
  const pc = hi > lo ? Math.round(Math.max(0, Math.min(1, (Number(d.value) - lo) / (hi - lo))) * 100) : 0;
  text.textContent = d.text === "True" && d.style !== "thin" && d.busy !== "True" ? pc + "%" : "";
  text.style.color = pc > 55 && d.style !== "blocks" ? "#fff" : "#111827";
}
const BAR_PROPS = { Value: "value", Minimum: "min", Maximum: "max", BarStyle: "style", ShowText: "text", IsIndeterminate: "busy", Orientation: "upright" };

// timers: each runs its OnTick handler every Interval milliseconds while it is on
const ticking = {};
function setTimer(e) {
  clearInterval(ticking[e.id]);
  delete ticking[e.id];
  const h = VML.handlers.find(x => x.id === e.id && x.event === "OnTick");
  if (h && e.dataset.on === "true") ticking[e.id] = setInterval(() => handle(h.handler, h.name), Math.max(1, Number(e.dataset.interval) || 1000));
}

// On a phone (any screen without room to spare), the whole form is scaled to the screen's width, up or down, and
// given the screen's height at that scale, so what is anchored to the bottom reaches the bottom: a form drawn 360
// wide fills a 412-wide phone edge to edge rather than sitting to one side of it. PhoneFit=None on the Window turns
// this off. SCALE is what one form pixel measures on screen.
let SCALE = 1;
function fitScreen() {
  const w = document.getElementById("vml_window"), [dw, dh] = VML.design || [0, 0];
  // With plenty of room (half as wide again as the form, or more: a computer's browser, a tablet), the form is a window in the middle of the
  // page at the size it was drawn, not stretched across it. WebFit=Fill on the Window fills the page instead.
  const spare = dw > 0 && dh > 0 && window.innerWidth >= dw * 1.5 && window.innerWidth >= dw + 240;
  const narrow = VML.fit !== "None" && dw > 0 && !spare && window.innerWidth !== dw;
  const roomy = !narrow && VML.webFit !== "Fill" && spare;
  document.body.classList.toggle("phone", narrow);
  document.body.classList.toggle("framed", roomy);
  if (roomy) {
    // a browser window shorter than the form: the whole form a little smaller, never its foot cut off
    const room = window.innerHeight - 32;
    SCALE = dh > room ? room / dh : 1;
    w.style.cssText = `inset:auto;left:${Math.round((window.innerWidth - dw * SCALE) / 2)}px;top:${Math.max(16, Math.round((window.innerHeight - dh * SCALE) / 2))}px;width:${dw}px;height:${dh}px` +
      (SCALE < 1 ? `;transform-origin:0 0;transform:scale(${SCALE})` : "");
    document.querySelectorAll(".pbar").forEach(drawBar);
    return;
  }
  if (!narrow) {
    if (SCALE !== 1 || w.style.cssText) { SCALE = 1; w.style.cssText = ""; }
    return;
  }
  SCALE = window.innerWidth / dw;
  let tall = Math.max(window.innerHeight / SCALE, VML.fit === "Width" ? dh : 0), left = 0;
  if (tall < dh) {                                   // a screen shorter than the form at that width: fit its height instead, centred
    SCALE = window.innerHeight / dh; tall = dh; left = Math.round((window.innerWidth - dw * SCALE) / 2);
  }
  w.style.inset = "auto"; w.style.left = left + "px"; w.style.top = "0";
  w.style.width = dw + "px"; w.style.height = tall + "px";
  w.style.transformOrigin = "0 0"; w.style.transform = `scale(${SCALE})`;
  document.querySelectorAll(".pbar").forEach(drawBar);
}
window.addEventListener("resize", fitScreen);
window.addEventListener("orientationchange", fitScreen);

// The app bar (AppBar=true): Terms · About · version, and a ⚠ when a newer version is out (looked for once a day):
// red for a new major version, yellow for a minor one; a fix only shows in About, which offers it. In the phone app
// installing opens the new APK for Android to install; in a browser it loads the page afresh.
function appBar() {
  const A = VML.appBar;
  if (!A || document.getElementById("vml_appbar")) return;
  const bar = document.createElement("div");
  bar.id = "vml_appbar";
  const link = (text, act) => { const a = document.createElement("a"); a.textContent = text; a.onclick = act; return a; };
  const dot = () => { const d = document.createElement("span"); d.textContent = "·"; return d; };
  let latest = "";
  const install = () => {
    if (DEV && DEV.open) DEV.open(A.updateApk || A.page || A.updateFrom);
    else if (A.page) window.open(A.page, "_blank");
    else { const u = new URL(location.href); u.searchParams.set("v", latest); location.replace(u.toString()); }
  };
  const about = () => {
    const text = [`${A.title} ${A.version}`.trim(), A.about ? "\n" + A.about : "", `\nMade with Visualised ${A.made}.`].filter(Boolean).join("\n");
    if (latest) { if (confirm(text + `\n\n${A.title} ${latest} is available. Download it now?`)) install(); }
    else alert(text);
  };
  if (A.terms) bar.append(link("Terms", () => window.marked ? mdBox(A.terms, "Terms") : Vml("OpenUrl", A.terms)), dot());
  bar.append(link("About", about));
  if (A.version) bar.append(dot(), link("v" + A.version, about));
  const hz = link("⚠", () => { if (confirm(`${A.title} ${latest} is out (this is ${A.version}).\n\nInstall it now?`)) install(); });
  hz.className = "hz";
  bar.append(hz);
  const host = el("StatusBar");
  if (host) { bar.classList.add("inbar"); if (getComputedStyle(host).position === "static") host.style.position = "relative"; host.appendChild(bar); }
  else document.getElementById("vml_window").appendChild(bar);
  const from = A.updateFrom;
  if (!from || !A.version) return;
  const gh = /^(?:github:|https?:\/\/(?:www\.)?github\.com\/)([\w.-]+)\/([\w.-]+?)(?:\.git)?(?:\/.*)?$/i.exec(from);
  if (gh) A.page = `https://github.com/${gh[1]}/${gh[2]}/releases/latest`;
  const KEY = `vmlupd:${from}`, number = v => (String(v).match(/\d+/g) || []).slice(0, 4).map(Number);
  const newer = (a, b) => { const x = number(a), y = number(b); for (let i = 0; i < Math.max(x.length, y.length); i++) { if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) > (y[i] || 0); } return false; };
  const show = v => {
    if (!v || !newer(v, A.version)) return;
    latest = v;
    const a = number(v), b = number(A.version);
    const major = (a[0] || 0) > (b[0] || 0), minor = !major && ((a[0] || 0) === (b[0] || 0) && (a[1] || 0) > (b[1] || 0));
    if (!major && !minor) return;                        // a fix: About offers it, the bar stays quiet
    hz.classList.toggle("major", major);
    hz.textContent = "⚠ " + v; hz.title = `${A.title} ${v} is out (this is ${A.version})`; hz.style.display = "inline-block";
  };
  const read = text => { const m = /^@Window\b[^\n]*\n(?:(?!@)[^\n]*\n)*?Version=([^\n\r]*)/m.exec(text || ""); return m ? m[1].trim() : ""; };
  let kept = null;
  try { kept = JSON.parse(localStorage.getItem(KEY) || "null"); } catch (err) {}
  if (kept && Date.now() - kept.at < 86400000) { show(kept.v); return; }
  const got = text => { const v = read(text); if (v) { try { localStorage.setItem(KEY, JSON.stringify({ at: Date.now(), v })); } catch (err) {} } show(v); };
  setTimeout(() => {
    if (gh) {                                            // a GitHub release: its tag, from GitHub's API (pages may ask it)
      const api = `https://api.github.com/repos/${gh[1]}/${gh[2]}/releases/latest`;
      const tag = t => { try { const v = String(JSON.parse(t).tag_name || "").replace(/^v/i, ""); if (v) { try { localStorage.setItem(KEY, JSON.stringify({ at: Date.now(), v })); } catch (err) {} } show(v); } catch (err) {} };
      if (DEV && DEV.fetch) { const id = String(++asked); waitingFor[id] = a => tag(a); DEV.fetch(id, api, ""); }
      else fetch(api).then(r => r.ok ? r.text() : "").then(tag).catch(() => {});
      return;
    }
    if (DEV && DEV.fetch) { const id = String(++asked); waitingFor[id] = a => got(a); DEV.fetch(id, from, ""); }
    else fetch(from, { headers: { Range: "bytes=0-32767" }, cache: "no-store" }).then(r => r.ok ? r.text() : "").then(got).catch(() => {});
  }, 1500);
}

// Calendar (vml/pickers.py): a month to pick a day from. Picking runs ValueChanged (an "input" event, as the others).
function drawCal(e) {
  const iso = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const sel = e.dataset.value || iso(new Date());
  const m = e._month || new Date(sel + "T12:00:00");
  e._month = new Date(m.getFullYear(), m.getMonth(), 1, 12);
  const first = e._month, start = (first.getDay() + 6) % 7, days = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
  const lo = e.dataset.min || "", hi = e.dataset.max || "";
  let h = `<div class="hd"><b data-go="-1">‹</b><span>${first.toLocaleDateString(undefined, { month: "long", year: "numeric" })}</span><b data-go="1">›</b></div><div class="gr">`;
  for (const d of ["M", "T", "W", "T", "F", "S", "S"]) h += `<i>${d}</i>`;
  for (let i = 0; i < start; i++) h += "<span class='out'></span>";
  for (let d = 1; d <= days; d++) {
    const v = iso(new Date(first.getFullYear(), first.getMonth(), d, 12));
    h += `<span data-d="${v}" class="${v === sel ? "on" : ""}${(lo && v < lo) || (hi && v > hi) ? " out" : ""}">${d}</span>`;
  }
  e.innerHTML = h + "</div>";
}
document.addEventListener("click", ev => {
  const cal = ev.target.closest(".vcal");
  if (cal) {
    const go = ev.target.dataset.go, d = ev.target.dataset.d;
    if (go) { cal._month = new Date(cal._month.getFullYear(), cal._month.getMonth() + Number(go), 1, 12); drawCal(cal); }
    else if (d) { cal.dataset.value = d; drawCal(cal); cal.dispatchEvent(new Event("input")); }
    return;
  }
  const tb = ev.target.closest(".tbtn");
  if (tb && !tb.disabled) { tb.setAttribute("aria-pressed", tb.getAttribute("aria-pressed") === "true" ? "false" : "true"); tb.dispatchEvent(new Event("input")); }
}, true);

// Markdown (vml/mdview.py): MarkdownView, MarkdownEditor, and a reader box for ShowMarkdown, EditMarkdown, Help and
// the app bar's Terms, so reading them doesn't mean leaving the app. Raw HTML in Markdown is shown as text, never run.
const HELP_RAW = "https://raw.githubusercontent.com/wiki/wallisoft/vml/", HELP_WEB = "https://github.com/wallisoft/vml/wiki/";
function mdHtml(text) {
  if (!window.marked) return "<pre>" + String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;") + "</pre>";
  if (!mdHtml.ready) {
    const plain = x => String(typeof x === "string" ? x : (x && x.text) || "").replace(/&/g, "&amp;").replace(/</g, "&lt;");
    marked.use({ gfm: true, renderer: { html: plain } });
    mdHtml.ready = true;
  }
  return marked.parse(String(text ?? ""));
}
const mdSlug = t => String(t).replace(/<[^>]+>/g, "").trim().toLowerCase().replace(/[^\w\- ]/g, "").replace(/ /g, "-");
function mdDraw(view, text) {
  view._md = String(text ?? "");
  view.innerHTML = mdHtml(view._md);
  view.querySelectorAll("h1,h2,h3,h4,h5,h6").forEach(h => { if (!h.id) h.id = mdSlug(h.textContent); });
  view.querySelectorAll("a[href]").forEach(a => { if (/^\s*(javascript|data|vbscript):/i.test(a.getAttribute("href"))) a.removeAttribute("href"); });
}
function mdSource(src) {
  const s = String(src || "").trim();
  const wiki = /^https?:\/\/github\.com\/wallisoft\/vml\/wiki\/?([^?#]*)(?:#(.*))?$/i.exec(s);
  if (wiki) return { kind: "help", page: wiki[1] || "Home", anchor: wiki[2] || "" };
  if (/^help:/i.test(s)) { const [page, anchor = ""] = s.slice(5).split("#"); return { kind: "help", page: page || "Home", anchor }; }
  if (/^https?:\/\//i.test(s) || /^[\w./-]+\.(md|markdown|txt|html?)(#.*)?$/i.test(s)) { const [url, anchor = ""] = s.split("#"); return { kind: "url", url, anchor }; }
  return { kind: "text", text: s, anchor: "" };
}
function mdWeb(where) { return where.kind === "help" ? HELP_WEB + where.page + (where.anchor ? "#" + where.anchor : "") : where.kind === "url" ? where.url : ""; }
// Show a source in a view: text now, or fetched. done(title) when it's there.
function mdLoad(view, where, done) {
  const anchor = () => { if (where.anchor) { const h = view.querySelector("#" + CSS.escape(mdSlug(where.anchor))) || view.querySelector("#" + CSS.escape(where.anchor)); if (h) h.scrollIntoView(); } else view.scrollTop = 0; };
  view.style.padding = ""; view.style.overflow = "";
  const shown = (text, isHtml) => {
    if (isHtml) {
      const d = new DOMParser().parseFromString(text, "text/html");
      d.querySelectorAll("script,style,noscript,nav,header,footer,iframe,object,embed,link,meta").forEach(x => x.remove());
      d.querySelectorAll("*").forEach(x => [...x.attributes].forEach(a => { if (/^on/i.test(a.name) || /^\s*javascript:/i.test(a.value)) x.removeAttribute(a.name); }));
      view._md = ""; view.innerHTML = d.body ? d.body.innerHTML : "";
      done && done(d.title || "");
    } else { mdDraw(view, text); const h = /^#\s+(.+)$/m.exec(text); done && done(h ? h[1].trim() : ""); }
    anchor();
  };
  if (where.kind === "text") return shown(where.text, false);
  const url = where.kind === "help" ? HELP_RAW + where.page + ".md" : where.url;
  view.innerHTML = '<p style="color:#6B7280">Loading…</p>';
  fetch(url).then(r => r.ok ? r.text().then(t => shown(t, /html/i.test(r.headers.get("content-type") || "") && !/\.md$/i.test(url))) : Promise.reject())
    .catch(() => {
      const web = mdWeb(where), q = String(web).replace(/"/g, "&quot;");
      // another site that doesn't share its pages with scripts (no CORS): show it in a frame instead, still in the app
      if (where.kind === "url" && /^https?:/i.test(web)) { view.innerHTML = `<iframe src="${q}" style="width:100%;height:100%;border:0;display:block" referrerpolicy="no-referrer"></iframe>`; view.style.padding = "0"; view.style.overflow = "hidden"; done && done(""); return; }
      view.innerHTML = `<p style="color:#6B7280">This page couldn't be loaded here. ${web ? `<a href="${q}" target="_blank" rel="noopener">Open it in a new tab</a>.` : ""}</p>`;
    });
}
// Links inside a view: #heading scrolls, help and .md pages open in place, other sites in a new tab.
function mdFollow(view, where, go) {
  view.addEventListener("click", ev => {
    const a = ev.target.closest("a[href]"); if (!a) return;
    const href = a.getAttribute("href");
    if (href.startsWith("#")) { ev.preventDefault(); const h = view.querySelector("#" + CSS.escape(href.slice(1))); if (h) h.scrollIntoView(); return; }
    if (/^(mailto|tel):/i.test(href)) return;
    const here = where();
    let next = null;
    if (/^https?:\/\//i.test(href)) { const w = mdSource(href); if (w.kind === "help" || /\.md(#|$)/i.test(href)) next = w; }
    else if (here.kind === "help") next = mdSource("help:" + href.replace(/^\.\//, ""));
    else if (here.kind === "url") { const [u, anchor = ""] = new URL(href, new URL(here.url, location.href)).href.split("#"); if (/\.md$/i.test(u)) next = { kind: "url", url: u, anchor }; }
    ev.preventDefault();
    if (next) go(next); else window.open(a.href, "_blank", "noopener");
  });
}
function mdBox(source, title = "", editable = false, handler = "") {
  document.getElementById("vml_mdbox")?.remove();
  const meta = document.querySelector('meta[name="theme-color"]'), bar = (meta && meta.content) || "#6B7280";
  const rgb = (bar.match(/[0-9a-f]{2}/gi) || ["6B", "72", "80"]).slice(0, 3).map(h => parseInt(h, 16));
  const light = (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255;
  const edge = light > 0.82 ? "#6B7280" : bar, ink = (light > 0.82 || light < 0.6) ? "#fff" : "#111827";
  const shade = document.createElement("div");
  shade.id = "vml_mdbox";
  shade.style.setProperty("--edge", edge); shade.style.setProperty("--ink", ink);
  shade.innerHTML = `<div class="box" role="dialog" aria-modal="true"><div class="bar"><span></span><button title="Close">✕</button></div>
    <div class="tools"><button class="bk" title="Back">◀</button><button class="fw" title="Forward">▶</button><button class="hm" title="Contents">⌂</button><button class="md">Edit</button><span class="sp"></span><button class="web" title="Open in a new tab">↗</button></div>
    <div class="main"><div class="vmd"></div></div><div class="foot"></div></div>`;
  document.body.appendChild(shade);
  const q = s => shade.querySelector(s), view = q(".main .vmd"), cap = q(".bar span");
  let where = mdSource(source), back = [], fwd = [], editor = null;
  const name = t => { cap.textContent = title || t || "Help"; };
  const tools = () => {
    q(".bk").disabled = !back.length; q(".fw").disabled = !fwd.length;
    q(".hm").style.display = where.kind === "help" && !editor ? "" : "none";
    q(".web").style.display = mdWeb(where) && !editor ? "" : "none";
    q(".bk").style.display = q(".fw").style.display = editor ? "none" : "";
    q(".md").style.display = editable ? "" : "none"; q(".md").textContent = editor ? "Preview" : "Edit";
  };
  const go = (next, remember = true) => { if (remember) { back.push(where); fwd = []; } where = next; mdLoad(view, where, name); tools(); };
  mdFollow(view, () => where, go);
  const close = () => { shade.remove(); document.removeEventListener("keydown", key, true); };
  const key = ev => { if (ev.key === "Escape") { ev.stopPropagation(); close(); } };
  document.addEventListener("keydown", key, true);
  q(".bar button").onclick = close;
  q(".bk").onclick = () => { if (back.length) { fwd.push(where); go(back.pop(), false); } };
  q(".fw").onclick = () => { if (fwd.length) { back.push(where); go(fwd.pop(), false); } };
  q(".hm").onclick = () => go(mdSource("help:Home"));
  q(".web").onclick = () => window.open(mdWeb(where), "_blank", "noopener");
  const toggle = () => {
    if (editor) { const t = editor.querySelector("textarea").value; editor.remove(); editor = null; view.style.display = ""; where = { kind: "text", text: t, anchor: "" }; mdDraw(view, t); }
    else {
      editor = document.createElement("div"); editor.className = "vmde"; editor.style.border = "none";
      editor.innerHTML = '<textarea spellcheck="true"></textarea><div class="vmd"></div>';
      const ta = editor.querySelector("textarea"), pv = editor.querySelector(".vmd");
      ta.value = view._md || ""; mdDraw(pv, ta.value);
      ta.addEventListener("input", () => mdDraw(pv, ta.value));
      view.style.display = "none"; q(".main").appendChild(editor); ta.focus();
    }
    tools();
  };
  q(".md").onclick = toggle;
  if (editable) {
    const foot = q(".foot"), cancel = document.createElement("button"), save = document.createElement("button");
    cancel.textContent = "Cancel"; save.textContent = "Save"; save.className = "go";
    cancel.onclick = close;
    save.onclick = () => { const t = editor ? editor.querySelector("textarea").value : (view._md || ""); close(); if (handler) run(handler, [t]); };
    foot.append(cancel, save);
  } else q(".foot").style.display = "none";
  name(""); mdLoad(view, where, name); tools();
  if (editable) toggle();
  return shade;
}

function wire() {
  document.querySelectorAll(".sbar").forEach(sbarDraw);
  document.querySelectorAll(".vtabs").forEach(t => t.querySelector(".vtabh").addEventListener("click", ev => {
    const b = ev.target.closest("button");
    if (b && tabPick(t, [...b.parentNode.children].indexOf(b))) t.dispatchEvent(new Event("change"));   // SelectionChanged
  }));
  document.querySelectorAll(".vtool").forEach(t => t.addEventListener("click", ev => {                       // (before OnClick)
    const b = ev.target.closest("button");
    settings.toolbar_item = b ? b.textContent : ""; settings.toolbar_index = b ? b.dataset.i : "-1";
    if (b && b.dataset.run) handle(b.dataset.run, t.dataset.name);
  }, true));
  setInterval(() => document.querySelectorAll(".sbar").forEach(sbarDraw), 1000);
  document.querySelectorAll(".vcal").forEach(drawCal);
  document.querySelectorAll(".vmd[data-src], .vmd[data-md]").forEach(v => {
    let where = v.dataset.src ? mdSource(v.dataset.src) : { kind: "text", text: v.dataset.md.replace(/\\n/g, "\n"), anchor: "" };
    v._where = () => where;
    mdLoad(v, where);
    mdFollow(v, () => where, next => { where = next; mdLoad(v, where); });
    v._go = next => { where = next; mdLoad(v, where); };
  });
  document.querySelectorAll(".vmde").forEach(ed => {
    const ta = ed.querySelector("textarea"), pv = ed.querySelector(".vmd");
    mdDraw(pv, ta.value);
    ta.addEventListener("input", () => mdDraw(pv, ta.value));
  });
  appBar();
  if (VML.turn && VML.turn !== "Any") commands.PhoneTurn(VML.turn);   // (PhoneTurn= on the Window: held one way up)
  fitScreen();
  offerApp();
  document.querySelectorAll(".pbar").forEach(drawBar);
  document.querySelectorAll('[data-type="Timer"]').forEach(setTimer);
  for (const h of VML.handlers) {
    const outer = document.getElementById(h.id);
    if (!outer) continue;
    // a checkbox is a <label> around an <input>: listen on the input, or label clicks fire twice
    const e = outer.matches("label.cb") ? outer.querySelector("input") : outer;
    const go = d => handle(h.handler, h.name, d);
    const map = {
      OnClick: () => e.addEventListener("click", ev => { if (outer.dataset.type === "MenuItem") { ev.stopPropagation(); if (e.querySelector(".drop")) return; closeMenus(); } go(); }),
      OnChecked: () => e.addEventListener("change", () => go()),
      TextChanged: () => e.addEventListener("input", () => go()),
      ValueChanged: () => e.addEventListener(e.matches(".acb") ? "change" : "input", () => go()),
      SelectionChanged: () => e.addEventListener("change", () => go()),
      OnKeyDown: () => e.addEventListener("keydown", ev => go(keyDetails(ev))),
      OnKeyUp: () => e.addEventListener("keyup", ev => go(keyDetails(ev))),
      OnPointerPressed: () => outer.addEventListener("mousedown", ev => go(pointer(ev, outer))),
      OnPointerReleased: () => outer.addEventListener("mouseup", ev => go(pointer(ev, outer))),
      OnPointerMoved: () => outer.addEventListener("mousemove", ev => go(pointer(ev, outer))),
      OnDoubleClick: () => outer.addEventListener("dblclick", () => go()),
      OnLostFocus: () => e.addEventListener("blur", () => go()),
      OnGotFocus: () => e.addEventListener("focus", () => go()),
    };
    (map[h.event] || (() => {}))();
  }
}

// menus: click a caption to open it; moving across the bar switches menus while one is open
function closeMenus() { document.querySelectorAll(".mtop.open").forEach(m => m.classList.remove("open")); document.querySelectorAll(".ctx").forEach(m => m.style.display = "none"); }
document.querySelectorAll(".mtop").forEach(t => {
  t.addEventListener("click", ev => { if (ev.target.closest(".drop")) return; const was = t.classList.contains("open"); closeMenus(); if (!was) t.classList.add("open"); ev.stopPropagation(); });
  t.addEventListener("mouseenter", () => { if (document.querySelector(".mtop.open")) { closeMenus(); t.classList.add("open"); } });
});
document.addEventListener("click", ev => { if (!ev.target.closest(".drop")) closeMenus(); });
document.addEventListener("contextmenu", ev => { if (VML.handlers.some(h => h.event === "OnPointerPressed")) ev.preventDefault(); });
document.addEventListener("keydown", ev => { if (ev.key === "Escape") closeMenus(); });
// The window's own OnKeyDown and OnKeyUp: any key, wherever the focus is, unless it is being typed into a box.
// Space and Enter then belong to the window, and aren't also a click on whichever button was touched last.
for (const [type, handler] of [["keydown", VML.onKeyDown], ["keyup", VML.onKeyUp]]) {
  if (!VML.onKeyDown && !VML.onKeyUp) break;
  document.addEventListener(type, ev => {
    const t = ev.target;
    if (t && t.matches && (t.matches("input,textarea,select") || t.isContentEditable)) return;
    if (ev.key === " " || ev.key === "Enter") ev.preventDefault();
    if (handler) handle(handler, VML.form, keyDetails(ev));
  });
}

wire();
try {
  // bundled in the page (offline), or fetched from the CDN
  const { LuaFactory } = window.wasmoon ? window.wasmoon : await import("%%WASMOON%%");
  if (VML.data) {                                          // only pages that use a database carry the engine for one
    try {
      const init = window.initSqlJs || await new Promise((ok, no) => {      // not bundled: fetch it
        const t = document.createElement("script"); t.src = VML.sqljs + "sql-wasm.js";
        t.onload = () => ok(window.initSqlJs); t.onerror = no; document.head.appendChild(t); });
      SQL = await init(window.VML_SQLWASM ? { wasmBinary: b64bytes(window.VML_SQLWASM) } : { locateFile: f => VML.sqljs + f });
    } catch (err) { console.error("the database engine couldn't load:", err); }
  }
  const factory = new LuaFactory(window.VML_WASM);
  await factory.mountFile("dkjson.lua", DKJSON);
  lua = await factory.createEngine();
  lua.global.set("Vml", Vml);
  lua.global.set("print", (...a) => console.log("[lua]", ...a));
  await lua.doString("Project = {}; __vml_scripts = {}");
  for (const m of VML.modules || []) {                     // a project's modules: there for every script
    try { await lua.doString(m.code); } catch (err) { console.error(`module ${m.name} has an error:`, err); }
  }

  for (const [name, s] of Object.entries(VML.scripts)) {
    if (s.interp !== "lua") continue;
    try { await lua.doString(`__vml_scripts[${JSON.stringify(name)}] = function(...) local args = {...}; local arg = args\n${s.code}\nend`); }
    catch (err) { console.error(`script ${name} has an error:`, err); }
  }
  fns = { get: name => lua.global.get("__vml_scripts")[name] };
  status.textContent = ""; status.dataset.ready = "1";
  if (VML.onOpened) handle(VML.onOpened, VML.form);
  refill();                                                // controls that fill themselves, once OnOpened has set things up
} catch (err) {
  status.textContent = "Lua couldn't load (offline?): scripts are off";
  console.error(err);
}
</script>
</body>
</html>
"""
