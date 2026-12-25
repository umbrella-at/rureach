"""`rureach uninstall`: takes away what install.sh and setup put on the machine, and nothing else."""
from __future__ import annotations

from .dialog import Dialog
from .host import COPY, SERVICE, TMP_END, Host

HISTORY_FILES = {"state.db" + end for end in ("", "-wal", "-shm", "-journal", ".lock")}


def settings_file(name: str) -> bool:
    return name in ("config.yaml", ".env") or bool(COPY.fullmatch(name)) or name.endswith(TMP_END)


def uninstall(host: Host, d: Dialog) -> int:
    paths = host.paths
    settings, history = paths.config.parent, paths.state
    # decided before anything is removed: what proves that the clone is ours goes away too
    own_app, own_wrapper = host.app_is_ours(), host.wrapper_is_ours()
    changes = host.clone_changes() if own_app else []

    d.say("Удаление rureach: слежение прекратится, сообщения приходить перестанут.")
    if not d.yes("Удалить rureach?", default=False):
        d.say("Ничего не удалено.")
        return 1
    drop_settings = settings.exists() and d.yes(f"Удалить и настройки ({settings}: список серверов и токен бота)?", default=False)
    drop_history = history.exists() and d.yes(f"Удалить и историю проверок ({history})?", default=False)
    if changes:
        d.say(f"В {paths.app} есть файлы, которых в rureach не было, или правки в его файлах:")
        for line in changes[:10]:
            d.say(f"  {line}")
        if len(changes) > 10:
            d.say(f"  и ещё {len(changes) - 10}")
        own_app = d.yes(f"Удалить {paths.app} вместе с ними?", default=False)

    d.say()
    # The unit file goes near the end: while it is there, an uninstall cut short can be run again
    host.stop_service()
    d.say("Служба остановлена.")
    drop_ins = paths.unit.with_name(paths.unit.name + ".d")
    if drop_ins.exists():
        d.say(f"Оставлено: {drop_ins}, это ваши дополнения к службе")
    for folder, ours, drop, what in (
        (settings, settings_file, drop_settings, "настройки"), (history, HISTORY_FILES.__contains__, drop_history, "история"),
    ):
        if not folder.exists():
            continue
        if not drop:
            host.lock_away(folder)
            d.say(f"Оставлено: {what}, {folder}")
            continue
        left = host.remove_files(folder, ours)
        stuck = [name for name in left if ours(name)]
        if stuck:
            d.say(f"Не удалось удалить в {folder}: {', '.join(stuck)}")
        elif left:
            d.say(f"Удалено: {what}. Каталог {folder} остался, в нём есть и другие файлы: {', '.join(left[:5])}")
        else:
            d.say(f"Удалено: {what}, {folder}")
    if host.remove_user():
        d.say(f"Удалён пользователь: {SERVICE}")
    host.remove_service()
    d.say(f"Удалена служба: {paths.unit}")
    if own_wrapper:
        paths.wrapper.unlink(missing_ok=True)
        d.say(f"Удалена команда: {paths.wrapper}")
    elif paths.wrapper.exists():
        d.say(f"Оставлено: {paths.wrapper}, это другая программа")
    if own_app:  # last: this very program runs from there
        host.remove_app()
        d.say(f"Удалена программа: {paths.app}")
    elif paths.app.exists():
        d.say(f"Оставлено: {paths.app}")
    d.say("Готово. Программы git и uv остались: ими может пользоваться не только rureach.")
    return 0
