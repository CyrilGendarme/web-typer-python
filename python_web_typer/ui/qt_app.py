"""The QApplication shared by the control panel and the CAPTCHA popup, themed by qt_ui_kit."""

import sys

from PyQt6.QtWidgets import QApplication

from qt_ui_kit import apply_theme

__all__ = ["qt_app"]

_THEMED = "_social_media_clicker_themed"


def qt_app() -> QApplication:
    """The existing QApplication (creating a second one crashes Qt) or a new one, themed once."""
    app = QApplication.instance() or QApplication(sys.argv)
    if not app.property(_THEMED):
        apply_theme(app)
        app.setProperty(_THEMED, True)
    return app
