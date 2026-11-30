import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {DaemonClient} from './daemonClient.js';

const MAX_ATTEMPTS = 3; // then only the password, until the next lock
// Activity this soon after locking is the hand that locked, such as releasing Super+L.
const ARM_DELAY_S = 5;

const STEPS = {
    look: 'Look at the camera',
    alone: 'Only you should be in view',
    turn: 'Turn your head to one side, then back',
    pin: 'Type your PIN, then press Enter',
    checking: 'Checking…',
};

const PIN_MAX_LENGTH = 8;

// While the screen is locked: when someone wakes it, checks their face once, and with the phone
// option asks the paired phone too. Unlocks if both agree. The password always works as well.
export class Unlocker {
    // argv is the daemon command for one unlock check.
    // debug(message) logs a step, if Debug logging is on.
    constructor(argv, {lockedByIntruder, debug}) {
        this._argv = argv;
        this._debug = debug;
        this._attempts = 0;
        this._daemon = null;
        this._result = null;
        this._watchId = 0;
        this._armTimer = 0;
        this._idleMonitor = global.backend.get_core_idle_monitor();

        // A message at the bottom of every screen, since you may be looking at any of them. It's
        // only on the lock screen while there's something to say: with it there all the time,
        // the lock screen sometimes froze.
        this._text = null;
        this._layer = null;
        // While the daemon waits for the PIN, a box for it under the message on the main screen.
        this._askingPin = false;
        this._pinEntry = null;
        this._previousFocus = null;
        Main.layoutManager.connectObject('monitors-changed', () => this._say(this._text), this);

        if (lockedByIntruder) {
            // Whoever made it lock may still be there, so it's for the password.
            this._say('Locked because someone else was in view. Use your password.');
            return;
        }
        this._debug('unlocker created');
        this._armTimer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, ARM_DELAY_S, () => {
            this._armTimer = 0;
            this._debug('unlocker armed');
            this._arm();
            return GLib.SOURCE_REMOVE;
        });
    }

    destroy() {
        this._debug('unlocker destroyed');
        if (this._armTimer)
            GLib.source_remove(this._armTimer);
        this._armTimer = 0;
        if (this._watchId)
            this._idleMonitor.remove_watch(this._watchId);
        this._watchId = 0;
        this._daemon?.stop();
        this._daemon = null;
        this._stopAskingPin();
        Main.layoutManager.disconnectObject(this);
        this._removeLayer();
    }

    _removeLayer() {
        this._layer?.destroy();
        this._layer = null;
        this._pinEntry = null;
    }

    // The lock screen's layer stretches its children over the whole desktop, so this layer does,
    // and places a box over each monitor inside it.
    _addLayer() {
        this._layer = new St.Widget({layout_manager: new Clutter.FixedLayout(), x_expand: true, y_expand: true});
        for (const monitor of Main.layoutManager.monitors) {
            const box = new St.Widget({
                layout_manager: new Clutter.BinLayout(),
                x: monitor.x, y: monitor.y, width: monitor.width, height: monitor.height,
            });
            const column = new St.BoxLayout({
                orientation: Clutter.Orientation.VERTICAL,
                style: 'spacing: 12px;',
                x_align: Clutter.ActorAlign.CENTER,
                y_align: Clutter.ActorAlign.END,
                x_expand: true,
                y_expand: true,
                margin_bottom: 96,
            });
            const label = new St.Label({
                style: 'font-size: 15pt; color: white; background-color: rgba(0,0,0,0.55); ' +
                    'padding: 10px 18px; border-radius: 12px; text-align: center;',
                x_align: Clutter.ActorAlign.CENTER,
            });
            label.text = this._text;
            column.add_child(label);
            if (this._askingPin && monitor.index === Main.layoutManager.primaryIndex)
                column.add_child(this._makePinEntry());
            box.add_child(column);
            this._layer.add_child(box);
        }
        Main.layoutManager.screenShieldGroup.add_child(this._layer);
        // Typing goes to the PIN box, rather than to the password field.
        this._pinEntry?.grab_key_focus();
    }

    _makePinEntry() {
        const entry = new St.PasswordEntry({
            style: 'font-size: 15pt; width: 220px; color: white; background-color: rgba(0,0,0,0.55); ' +
                'padding: 8px 14px; border-radius: 12px;',
            hint_text: 'PIN',
            can_focus: true,
            reactive: true,
            x_align: Clutter.ActorAlign.CENTER,
        });
        entry.clutter_text.max_length = PIN_MAX_LENGTH;
        entry.clutter_text.input_purpose = Clutter.InputContentPurpose.PIN;
        entry.clutter_text.connect('activate', () => this._sendPin(entry.text));
        entry.clutter_text.connect('key-press-event', (_actor, event) => {
            if (event.get_key_symbol() !== Clutter.KEY_Escape)
                return Clutter.EVENT_PROPAGATE;
            this._sendPin('');
            return Clutter.EVENT_STOP;
        });
        this._pinEntry = entry;
        return entry;
    }

    _askPin() {
        if (!this._askingPin)
            this._previousFocus = global.stage.get_key_focus();
        this._askingPin = true;
        this._say(STEPS.pin);
    }

    // Gives the keyboard back to whatever had it before, usually the password field.
    _stopAskingPin() {
        if (!this._askingPin)
            return;
        this._askingPin = false;
        const previous = this._previousFocus;
        this._previousFocus = null;
        try {
            if (previous?.get_stage())
                previous.grab_key_focus();
            else
                global.stage.set_key_focus(null);
        } catch {
            global.stage.set_key_focus(null); // it was destroyed meanwhile
        }
    }

    _sendPin(text) {
        if (!this._askingPin)
            return;
        this._stopAskingPin();
        this._daemon?.send(`pin ${text}`);
        this._say(STEPS.checking);
    }

    // Shows text on every screen, or removes the message with null. Rebuilt each time, which is
    // cheap, and also follows screens being plugged in or out.
    _say(text) {
        this._text = text ?? null;
        this._removeLayer();
        if (!this._text)
            return;
        this._addLayer();
    }

    // Waits for the next key press, click or mouse movement.
    _arm() {
        this._watchId = this._idleMonitor.add_user_active_watch(() => {
            this._watchId = 0;
            this._try();
        });
    }

    _try() {
        this._debug(`activity on the lock screen, attempt ${this._attempts + 1}`);
        if (this._daemon || this._attempts >= MAX_ATTEMPTS)
            return;
        this._attempts++;
        this._result = null;
        this._say('Starting the camera…');
        try {
            this._daemon = new DaemonClient(this._argv,
                message => this._onEvent(message),
                () => this._onExit());
        } catch (error) {
            this._daemon = null;
            this._fail(`Can't start Facelock: ${error.message}`);
        }
    }

    _onEvent(message) {
        switch (message.event) {
        case 'unlock_step':
            if (message.step === 'pin') {
                this._askPin();
            } else if (message.step === 'phone') {
                this._say(message.number === null || message.number === undefined
                    ? 'Approve on your phone'
                    : `Approve on your phone, and pick ${message.number}`);
            } else {
                this._say(STEPS[message.step] ?? null);
            }
            break;
        case 'unlock':
            this._result = message;
            break;
        case 'error':
            this._result = {ok: false, reason: message.message};
            break;
        }
    }

    _onExit() {
        this._daemon = null;
        this._stopAskingPin();
        const result = this._result ?? {ok: false, reason: 'Facelock stopped unexpectedly'};
        if (result.ok) {
            this._say(null);
            // Without the animation, as GNOME's own password unlock does. With it, GNOME's two
            // slide-away animations cancel each other, the lock screen stays marked as half
            // hidden, and the next lock never shows: the screen freezes on the last picture.
            Main.screenShield.deactivate(false);
        } else {
            this._fail(result.reason);
        }
    }

    _fail(reason) {
        reason = String(reason).replace(/\.$/, '');
        if (this._attempts >= MAX_ATTEMPTS) {
            this._say(`${reason}. Use your password.`);
            return;
        }
        this._say(`${reason}. Move the mouse or press a key to try again.`);
        this._arm();
    }
}
