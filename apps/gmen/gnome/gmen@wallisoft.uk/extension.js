// gmen window places: a GNOME add-on for gmen (https://gmen.vml.onl).
//
// On Wayland only the desktop itself may move a window, so gmen asks it to, here: over the session's D-Bus, at
// /uk/wallisoft/Gmen on the shell's own connection (org.gnome.Shell), interface uk.wallisoft.Gmen:
//     List()               the ordinary windows now open: id, pid, cls, title, x, y, w, h, monitor, max, min, x11
//     Screens()            each monitor's usable area: x, y, w, h
//                          (both as JSON, sent as base64 so that no title can upset the text it travels in)
//     Place("id x y w h")  put that window there (true if it was found); one string, so that a place off to the
//                          left (a minus number) is never mistaken for an option by the tool that calls this
//     Activate(id)         bring it to the front
//     Close(id)            ask it to close, as its own X would (version 2)
//     Maximize(id)         make it fill the screen it is on (version 3)
//     Version()
// Nothing else: no settings, nothing drawn, nothing kept, nothing done unless asked. Every call is wrapped so that a
// mistake here answers "no" and is never the desktop's problem.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const IFACE = `
<node>
  <interface name="uk.wallisoft.Gmen">
    <method name="List"><arg type="s" direction="out"/></method>
    <method name="Screens"><arg type="s" direction="out"/></method>
    <method name="Place"><arg type="s" direction="in"/><arg type="b" direction="out"/></method>
    <method name="Activate"><arg type="u" direction="in"/><arg type="b" direction="out"/></method>
    <method name="Close"><arg type="u" direction="in"/><arg type="b" direction="out"/></method>
    <method name="Maximize"><arg type="u" direction="in"/><arg type="b" direction="out"/></method>
    <method name="Version"><arg type="s" direction="out"/></method>
  </interface>
</node>`;

export default class GmenPlaces extends Extension {
    enable() {
        this._object = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
        this._object.export(Gio.DBus.session, '/uk/wallisoft/Gmen');
    }

    disable() {
        if (this._object) {
            this._object.unexport();
            this._object = null;
        }
    }

    _windows() {
        return global.get_window_actors()
            .map(actor => actor.meta_window)
            .filter(w => w && w.get_window_type() === Meta.WindowType.NORMAL);
    }

    _find(id) {
        return this._windows().find(w => w.get_id() === id) ?? null;
    }

    _send(what) {
        return GLib.base64_encode(new TextEncoder().encode(JSON.stringify(what)));
    }

    _big(w) {
        try {
            if (typeof w.is_maximized === 'function')
                return w.is_maximized();
            return w.get_maximized() !== 0;
        } catch (e) {
            return false;
        }
    }

    List() {
        try {
            return this._send(this._windows().map(w => {
                const r = w.get_frame_rect();
                return {
                    id: w.get_id(), pid: w.get_pid(), cls: w.get_wm_class() ?? '', title: w.get_title() ?? '',
                    x: r.x, y: r.y, w: r.width, h: r.height, monitor: w.get_monitor(),
                    max: this._big(w), min: !!w.minimized,
                    x11: w.get_client_type() === Meta.WindowClientType.X11,
                };
            }));
        } catch (e) {
            return '';
        }
    }

    Screens() {
        try {
            const space = global.workspace_manager.get_active_workspace();
            const out = [];
            for (let i = 0; i < global.display.get_n_monitors(); i++) {
                const r = space.get_work_area_for_monitor(i);
                out.push({x: r.x, y: r.y, w: r.width, h: r.height});
            }
            return this._send(out);
        } catch (e) {
            return '';
        }
    }

    Place(where) {
        try {
            const n = String(where).trim().split(/\s+/).map(v => parseInt(v, 10));
            if (n.length !== 5 || n.some(v => !Number.isFinite(v)))
                return false;
            const [id, x, y, w, h] = n;
            const win = this._find(id);
            if (!win || w < 60 || h < 40)
                return false;
            if (this._big(win)) {
                try {
                    win.unmaximize(Meta.MaximizeFlags.BOTH);
                } catch (e) {
                    win.unmaximize();                 // (newer desktops: no argument)
                }
            }
            win.move_resize_frame(true, x, y, w, h);
            return true;
        } catch (e) {
            return false;
        }
    }

    Activate(id) {
        try {
            const win = this._find(id);
            if (!win)
                return false;
            win.activate(global.get_current_time());
            return true;
        } catch (e) {
            return false;
        }
    }

    // (asked to close, as its own X would: it may still ask about unsaved work)
    Close(id) {
        try {
            const win = this._find(id);
            if (!win)
                return false;
            win.delete(global.get_current_time());
            return true;
        } catch (e) {
            return false;
        }
    }

    // (made to fill the screen it is on)
    Maximize(id) {
        try {
            const win = this._find(id);
            if (!win)
                return false;
            try {
                win.maximize(Meta.MaximizeFlags.BOTH);
            } catch (e) {
                win.maximize();                       // (newer desktops: no argument)
            }
            return true;
        } catch (e) {
            return false;
        }
    }

    Version() {
        return '3';
    }
}
