"""``ballast tray``: a tray or menu-bar icon that is only a client of the daemon's HTTP API.

* :mod:`.model` reads the daemon's answers and judges its health (pure).
* :mod:`.view` turns a :class:`~.model.Snapshot` into a menu (pure).
* :mod:`.session` talks to the daemon with the tokens ``ballastd.clientconf`` resolves.
* :mod:`.app` polls, asks for confirmation and performs actions.
* :mod:`.desktop` is the only module that needs the ``tray`` extra (pystray, Pillow).
* :mod:`.autostart` starts the tray at login, for this user only.
"""
