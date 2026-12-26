# scripts/window.py - the app's own window (embedded Chromium via PyQt6).
# Runs under the Nix helper interpreter, NOT the .venv.
#   window.py URL ICON          show the app window
#   window.py --pick-folder DIR native folder dialog; prints the chosen path
#   window.py --list-monitors   connected monitors as JSON
import json
import sys

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices, QIcon
from PyQt6.QtWebEngineCore import QWebEnginePage
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication, QFileDialog


class _LinkPage(QWebEnginePage):
    """Receives target=_blank links (About tab) and hands them to the desktop."""
    def acceptNavigationRequest(self, url, nav_type, is_main_frame):
        QDesktopServices.openUrl(url)
        self.deleteLater()
        return False


class _Page(QWebEnginePage):
    def createWindow(self, _type):
        return _LinkPage(self)


def main():
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Desktop-Capture-Nix25")
    if sys.argv[1] == "--list-monitors":
        found = []
        for s in app.screens():
            g, scale = s.geometry(), s.devicePixelRatio()
            found.append({"name": s.name(), "model": s.model().strip(),
                          "x": g.x(), "y": g.y(), "w": round(g.width() * scale),
                          "h": round(g.height() * scale), "scale": round(scale, 3),
                          "primary": s == app.primaryScreen()})
        print(json.dumps(found))
        return 0
    if sys.argv[1] == "--pick-folder":
        chosen = QFileDialog.getExistingDirectory(None, "Select Output Folder", sys.argv[2])
        if chosen:
            print(chosen)
        return 0
    view = QWebEngineView()
    view.setPage(_Page(view))
    view.setWindowTitle("Desktop-Capture-Nix25")
    view.setWindowIcon(QIcon(sys.argv[2]))
    view.resize(940, 780)
    view.setMinimumSize(800, 600)
    view.load(QUrl(sys.argv[1]))
    view.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
