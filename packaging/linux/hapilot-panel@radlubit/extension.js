import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GObject from 'gi://GObject';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

const HAPilotButton = GObject.registerClass(
class HAPilotButton extends PanelMenu.Button {
    _init() {
        super._init(0.5, 'HAPilot', false);

        const icon = new St.Icon({
            icon_name: 'go-home-symbolic',
            style_class: 'system-status-icon',
        });
        this.add_child(icon);

        this._addItem('Показать / скрыть панель', ['--toggle']);
        this._addItem('Открепить в окно / закрепить у трея', ['--toggle-mode']);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._addItem('Назад', ['--back']);
        this._addItem('На стартовую панель', ['--home']);
        this._addItem('Обновить страницу', ['--reload']);
        this._addItem('Открыть в браузере', ['--browser']);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._addItem('Настройки...', ['--settings']);
        this._addItem('Выход', ['--quit']);

        if (Clutter.ClickGesture) {
            for (const action of this.get_actions()) {
                if (action instanceof Clutter.ClickGesture)
                    this.remove_action(action);
            }
            const gesture = new Clutter.ClickGesture({recognize_on_press: true});
            gesture.connect('recognize', g => {
                const btn = g.get_button();
                if (btn === Clutter.BUTTON_PRIMARY)
                    this._run(['--toggle']);
                else if (btn === Clutter.BUTTON_SECONDARY)
                    this.menu.toggle();
            });
            this.add_action(gesture);
        }
    }

    _addItem(label, args) {
        const item = new PopupMenu.PopupMenuItem(label);
        item.connect('activate', () => this._run(args));
        this.menu.addMenuItem(item);
    }

    _run(args) {
        try {
            Gio.Subprocess.new(['/usr/bin/hapilot', ...args], Gio.SubprocessFlags.NONE);
        } catch (e) {
            console.error(`hapilot-panel: ${e}`);
        }
    }

    vfunc_event(event) {
        if (!Clutter.ClickGesture && event.type() === Clutter.EventType.BUTTON_PRESS) {
            const btn = event.get_button();
            if (btn === Clutter.BUTTON_PRIMARY) {
                this._run(['--toggle']);
                return Clutter.EVENT_STOP;
            }
            if (btn === Clutter.BUTTON_SECONDARY) {
                this.menu.toggle();
                return Clutter.EVENT_STOP;
            }
        }
        return Clutter.EVENT_PROPAGATE;
    }
});

export default class HAPilotExtension extends Extension {
    enable() {
        this._button = new HAPilotButton();
        Main.panel.addToStatusArea(this.uuid, this._button, 1, 'right');
    }

    disable() {
        if (this._button) {
            this._button.destroy();
            this._button = null;
        }
    }
}