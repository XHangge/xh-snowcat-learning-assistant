"""Keep Qt workers alive through native thread completion and defer window closure."""

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget


class XhanggeWorkerOwner:
    """Mixin for windows with background work; never destroy a running QThread."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._xhangge_workers = set()
        self._xhangge_closing = False
        self._xhangge_close_pending = False

    def _xhangge_track_worker(self, worker):
        self._xhangge_workers.add(worker)
        worker.finished.connect(self._xhangge_worker_finished)
        worker.finished.connect(worker.deleteLater)

    def _xhangge_worker_finished(self):
        self._xhangge_workers.discard(self.sender())

    def _xhangge_wait_before_close(self, finish_close, include_children=False):
        owners = [self]
        if include_children:
            owners += [child for child in self.findChildren(QWidget)
                       if isinstance(child, XhanggeWorkerOwner)]
        if not any(owner._xhangge_workers for owner in owners):
            return False
        if self._xhangge_close_pending:
            return True
        self._xhangge_close_pending = True
        for owner in owners:
            owner._xhangge_closing = True
            for worker in tuple(owner._xhangge_workers):
                stop = getattr(worker, "request_stop", None)
                if stop is not None:
                    stop()
        # Continue dispatching completion signals; do not close SQLite underneath workers.
        self.setEnabled(False)

        def poll():
            if any(owner._xhangge_workers for owner in owners):
                QTimer.singleShot(50, self, poll)
                return
            self._xhangge_close_pending = False
            self.setEnabled(True)
            finish_close()

        QTimer.singleShot(0, self, poll)
        return True
