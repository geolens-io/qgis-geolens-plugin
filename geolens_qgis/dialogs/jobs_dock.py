"""GeoLens Jobs: this session's publishes and the server jobs they started."""

from __future__ import annotations

import html
import shutil
import traceback
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from qgis.core import Qgis, QgsApplication, QgsMessageLog, QgsTask
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QObject, Qt, QTimer, pyqtSignal, pyqtSlot
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QHBoxLayout,
    QHeaderView,
    QPlainTextEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..client import GeoLensError
from ..i18n import tr
from ..publish import run as publish_run
from .result_card import Card, ResultCard, update_status

LOG_TAG = "GeoLens"
# How often jobs still running on the server are asked about once their
# publish has stopped following them.
POLL_MS = 5000

RUNNING = "running"
FINISHED = "finished"
FAILED = "failed"
CANCELLED = "cancelled"


@dataclass
class Run:
    """One publish in the Jobs dock."""

    title: str
    server: str
    client: Any
    task: Any = None
    server_url: str = ""
    # The publish's `Record`, which knows whether its project is still open.
    record: Any = None
    # The map id and the manifest keys the publish writes.
    keys: frozenset = frozenset()
    status: str = RUNNING
    progress: float = 0.0
    jobs: dict[str, publish_run.JobState] = field(default_factory=dict)
    outcome: Any = None
    card: Card | None = None
    messages: list = field(default_factory=list)
    # Consecutive failed status requests since its publish ended.
    poll_failures: int = 0
    # A restarted poll can answer for only some jobs.
    unknown_jobs: set[str] = field(default_factory=set)

    @property
    def polling_stopped(self) -> bool:
        return self.poll_failures >= publish_run.MAX_POLL_FAILURES

    def refresh_result(self):
        if self.outcome and self.outcome.map_waiting:
            advice = (
                publish_run.unconfirmed_text()
                if self.unknown_jobs
                else self.outcome.map_waiting
            )
            self.outcome.messages = [
                replace(m, message=advice) if m.code == publish_run.NOT_READY else m
                for m in self.outcome.messages
            ]
        if self.card:
            update_status(self.card, self.outcome, self.unknown_jobs)

    def missing_skip(self, job):
        if self.outcome and job.status == "not_found":
            for dataset in self.outcome.datasets:
                if dataset.job_id == job.job_id and dataset.job_missing:
                    return dataset
        return None

    def display_status(self) -> str:
        if self.status != FINISHED:
            return status_text(self.status)
        datasets = self.outcome.datasets if self.outcome else ()
        if self.unknown_jobs or any(d.job_missing for d in datasets):
            return tr("unknown")
        if any(
            d.job_id in self.jobs and not self.jobs[d.job_id].ended for d in datasets
        ):
            return tr("still being written")

        states = {
            "held" if job.held else job.status
            for job in self.jobs.values()
            if job.ended
        }
        # A refused or blocked dataset can have no server job.
        states.update(d.state for d in datasets if d.action in ("error", "blocked"))
        result = self.outcome.map if self.outcome else None
        if (
            result
            and result.get("action") == "error"
            and not publish_run.only_waiting_on_jobs(result)
        ):
            states.add(FAILED)
        if not states or states == {"complete"}:
            return status_text(FINISHED)
        if states == {FAILED, "complete"}:
            return tr("partial success")
        order = (FAILED, CANCELLED, "held", "not_found", "fanned_out", "complete")
        return ", ".join(status_text(state) for state in order if state in states)

    def job_status(self, job: publish_run.JobState) -> str:
        if self.missing_skip(job) or job.job_id in self.unknown_jobs:
            return tr("unknown")
        return status_text("held" if job.held else job.status)


def status_text(status: str) -> str:
    return {
        RUNNING: tr("running"),
        FINISHED: tr("finished"),
        FAILED: tr("failed"),
        CANCELLED: tr("cancelled"),
        "pending": tr("queued"),
        "complete": tr("complete"),
        "fanned_out": tr("split into several datasets"),
        "not_found": tr("not found"),
        "held": tr("held for review"),
    }.get(status, status)


def _retention_note(job: publish_run.JobState) -> str:
    if not job.retention_paused:
        return ""
    return publish_run.retention_text(job.name, job.retention_paused)


class _Watcher(QObject):
    """Receives a run's job snapshots on the GUI thread."""

    def __init__(self, dock, run):
        super().__init__(dock)
        self._dock = dock
        self._run = run

    @pyqtSlot(object)
    def jobs(self, snapshot):
        self._dock._jobs_changed(self._run, snapshot)

    @pyqtSlot(float)
    def progress(self, value):
        self._run.progress = value
        self._dock._refresh()


def _close_box(dialog):
    box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    button = box.button(QDialogButtonBox.StandardButton.Close)
    if button.text() == "Close":
        button.setText(tr("Close"))
    box.rejected.connect(dialog.reject)
    return box


class JobsDock(QDockWidget):
    """Lists publishes with their jobs: Cancel, View messages, View result.

    `run_finished` carries the `Run` once its publish task has ended and its
    keys are written.
    """

    run_finished = pyqtSignal(object)

    def __init__(self, iface, parent=None):
        super().__init__(tr("GeoLens Jobs"), parent or iface.mainWindow())
        self.setObjectName("GeoLensJobsDock")
        self.iface = iface
        self.runs: list[Run] = []
        self._watchers: dict[int, _Watcher] = {}
        # Tasks the dock started, kept alive until they end.
        self._keep: dict[int, QgsTask] = {}
        self._polling = False
        # Jobs with a Cancel request in flight.
        self._sending: set[str] = set()
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr("Item"), tr("Status"), tr("Progress")])
        self.tree.setAccessibleName(tr("GeoLens jobs"))
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.tree.header()
        # Item and Status share the width, so a long status can't push the
        # dataset's name out of a narrow dock.
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.tree, 1)
        buttons = QHBoxLayout()
        self.cancel_button = QPushButton(tr("&Cancel"))
        self.messages_button = QPushButton(tr("View &messages"))
        self.result_button = QPushButton(tr("View r&esult"))
        for button, handler in (
            (self.cancel_button, self.cancel_selected),
            (self.messages_button, self.show_messages),
            (self.result_button, self.show_result),
        ):
            button.setAccessibleName(button.text().replace("&", ""))
            button.clicked.connect(lambda *_, h=handler: h())
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.setWidget(widget)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.poll)
        self._update_buttons()

    # Runs

    def add_run(
        self,
        run: Run,
        task: publish_run.PublishTask,
        on_finished: Callable[[Run], None],
    ) -> None:
        """Follow `task`; `on_finished(run)` writes its keys once it ends."""
        run.task = task
        self.runs.insert(0, run)
        watcher = _Watcher(self, run)
        self._watchers[id(run)] = watcher
        task.jobs_changed.connect(watcher.jobs)
        task.progressChanged.connect(watcher.progress)

        def ended(*_):
            self._watchers.pop(id(run), None)
            run.task = None
            outcome = task.outcome
            run.outcome = outcome
            if task.isCanceled() and outcome.error is None:
                outcome.cancelled = True
            if task.folder is not None:
                # A task cancelled before it ran never removed its export.
                shutil.rmtree(task.folder, ignore_errors=True)
            if outcome.cancelled:
                run.status = CANCELLED
            elif outcome.error is not None:
                run.status = FAILED
            else:
                run.status = FINISHED
            run.progress = 100.0
            run.jobs = {job.job_id: job for job in task.publish.snapshot()}
            try:
                on_finished(run)
            except Exception as error:  # broad: a slot must not raise into Qt
                QgsMessageLog.logMessage(
                    "".join(traceback.format_exception(error)),
                    LOG_TAG,
                    Qgis.MessageLevel.Critical,
                )
            if sip.isdeleted(self):
                # The plugin unloaded while the publish ran; its keys are written.
                return
            self._refresh()
            self._start_polling()
            self.run_finished.emit(run)

        task.taskCompleted.connect(ended)
        task.taskTerminated.connect(ended)
        self._refresh()

    def _jobs_changed(self, run, snapshot):
        if run.task is not None:
            run.jobs = {job.job_id: job for job in snapshot}
            self._refresh()

    # Tree

    def _refresh(self):
        selected = self._selection()
        self.tree.clear()
        for run in self.runs:
            status = run.display_status()
            # QGIS reports 100 before it signals the task's final status.
            show_progress = run.status == RUNNING and run.progress < 100
            top = QTreeWidgetItem(
                [
                    tr("{title} ({server})").format(title=run.title, server=run.server),
                    status,
                    f"{int(run.progress)} %" if show_progress else "",
                ]
            )
            top.setData(0, Qt.ItemDataRole.UserRole, (id(run), ""))
            top.setToolTip(1, status)
            self.tree.addTopLevelItem(top)
            for job in run.jobs.values():
                progress = (
                    f"{int(job.progress * 100)} %"
                    if isinstance(job.progress, (int, float))
                    and not job.ended
                    and job.job_id not in run.unknown_jobs
                    else ""
                )
                text = run.job_status(job)
                if job.retention_paused:
                    text = tr("{status}, row retention paused").format(status=text)
                child = QTreeWidgetItem([job.name, text, progress])
                child.setToolTip(0, job.job_id)
                # A narrow dock cuts the status off, and a layer name is never markup.
                child.setToolTip(
                    1,
                    "".join(
                        f"<p>{html.escape(line)}</p>"
                        for line in (text, _retention_note(job))
                        if line
                    ),
                )
                child.setData(0, Qt.ItemDataRole.UserRole, (id(run), job.job_id))
                top.addChild(child)
                if selected == (id(run), job.job_id):
                    self.tree.setCurrentItem(child)
            top.setExpanded(True)
            if selected == (id(run), ""):
                self.tree.setCurrentItem(top)
        self._update_buttons()

    def _selection(self):
        item = self.tree.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None

    def selected(self) -> tuple[Run | None, publish_run.JobState | None]:
        found = self._selection()
        if not found:
            return None, None
        run_id, job_id = found
        run = next((r for r in self.runs if id(r) == run_id), None)
        if run is None:
            return None, None
        return run, run.jobs.get(job_id) if job_id else None

    def select(self, run: Run, job_id: str = "") -> None:
        for row in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(row)
            if top.data(0, Qt.ItemDataRole.UserRole) != (id(run), ""):
                continue
            if not job_id:
                self.tree.setCurrentItem(top)
            for index in range(top.childCount()):
                child = top.child(index)
                if child.data(0, Qt.ItemDataRole.UserRole) == (id(run), job_id):
                    self.tree.setCurrentItem(child)

    def _update_buttons(self):
        run, job = self.selected()
        if job is not None:
            self.cancel_button.setEnabled(
                job.job_id not in self._sending and not job.ended
            )
        else:
            self.cancel_button.setEnabled(run is not None and run.task is not None)
        self.messages_button.setEnabled(run is not None)
        self.result_button.setEnabled(run is not None and run.card is not None)

    # Actions

    def cancel_selected(self):
        run, job = self.selected()
        if run is None:
            return
        if job is None:
            if run.task is not None:
                run.task.cancel()
            return
        client = run.client
        job_id = job.job_id
        if job_id in self._sending:
            return
        self._sending.add(job_id)
        self._update_buttons()

        def finished(exception, _value=None):
            if sip.isdeleted(self):
                return
            self._sending.discard(job_id)
            if exception is not None:
                text = str(exception) if isinstance(exception, GeoLensError) else ""
                run.messages.append(
                    tr("Couldn't cancel the job for {job}: {error}").format(
                        job=job.name, error=text or repr(exception)
                    )
                )
                self._refresh()
                return
            current = run.jobs.get(job_id)
            if current and not current.ended:
                self._update_job(
                    run, current, {"id": job_id, "status": "cancelled"}, ""
                )
            self._refresh()
            self._start_polling()

        task = QgsTask.fromFunction(
            tr("Update a GeoLens job"),
            lambda _task: (client.cancel_job(job_id),),
            on_finished=finished,
            flags=QgsTask.Flag.Silent,
        )
        # Kept until it ends, or the task manager's only reference is lost.
        self._keep[id(task)] = task
        task.taskCompleted.connect(lambda: self._keep.pop(id(task), None))
        task.taskTerminated.connect(lambda: self._keep.pop(id(task), None))
        QgsApplication.taskManager().addTask(task)

    def _start_polling(self):
        for run in self.runs:
            run.poll_failures = 0
        if self._unwatched_open_jobs():
            if not self.timer.isActive():
                self.timer.start()
        elif not self._polling:
            self.timer.stop()

    def _unwatched_open_jobs(self):
        return [
            (run, job)
            for run in self.runs
            if run.task is None and not run.polling_stopped
            for job in run.jobs.values()
            if not job.ended
        ]

    def poll(self):
        """Ask the servers about jobs no running publish follows."""
        if self._polling:
            return
        open_jobs = self._unwatched_open_jobs()
        if not open_jobs:
            self.timer.stop()
            return
        by_client: dict[int, tuple[Any, list]] = {}
        for run, job in open_jobs:
            by_client.setdefault(id(run.client), (run.client, []))[1].append(job.job_id)

        # One task asks every connection: QGIS can leave one of several tasks
        # added together queued forever.
        def work():
            found = {}
            for key, (client, job_ids) in by_client.items():
                try:
                    entries = client.job_statuses(job_ids)
                    found[key] = {
                        str(entry.get("id")): (
                            entry,
                            publish_run.read_error(client, entry),
                        )
                        for entry in entries
                    }
                except Exception:  # broad: one connection must not hide another's jobs
                    found[key] = None
            return found

        def finished(exception, value=None):
            if sip.isdeleted(self):
                return
            self._polling = False
            found = value[0] if exception is None else {}
            for run in {id(run): run for run, _job in open_jobs}.values():
                if found.get(id(run.client)) is not None:
                    run.poll_failures = 0
                    continue
                run.poll_failures += 1
                if run.polling_stopped:
                    run.unknown_jobs = {
                        j.job_id for j in run.jobs.values() if not j.ended
                    }
                    run.refresh_result()
            for run, job in open_jobs:
                answer = (found.get(id(run.client)) or {}).get(job.job_id)
                if answer and not job.ended:
                    self._update_job(run, job, *answer)
            self._refresh()
            if not self._unwatched_open_jobs():
                self.timer.stop()

        self._polling = True
        task = QgsTask.fromFunction(
            tr("Check GeoLens jobs"),
            lambda _task: (work(),),
            on_finished=finished,
            flags=QgsTask.Flag.Silent,
        )
        self._keep[id(task)] = task
        task.taskCompleted.connect(lambda: self._keep.pop(id(task), None))
        task.taskTerminated.connect(lambda: self._keep.pop(id(task), None))
        QgsApplication.taskManager().addTask(task)

    def _update_job(self, run, job, entry, error):
        outcome = run.outcome
        dataset = publish_run.update_job(run.jobs, outcome, entry, error)
        recovered = job.job_id in run.unknown_jobs
        run.unknown_jobs.discard(job.job_id)
        if dataset is None:
            if recovered:
                run.refresh_result()
            return
        resolved = outcome.settle_job(dataset, job, run.client)
        if resolved and run.record is not None:
            run.record.release_create(resolved, job.job_id)
        if outcome.map_waiting:
            advice = outcome.map_waiting
            if all(j.ended for j in run.jobs.values()):
                advice = tr("Run Analyze and publish again.")
            outcome.map_waiting = outcome.map_advice(advice)
        run.refresh_result()

    def messages_text(self, run: Run, job=None) -> str:
        if job is not None:
            lines = [f"{job.name}: {run.job_status(job)}"]
            missing = run.missing_skip(job)
            reason = publish_run.job_reason(job)
            if missing:
                lines.append(missing.reason)
            elif reason:
                lines.append(reason)
                if not job.held:
                    lines.append(publish_run.failure_fix(job.status == "cancelled"))
            lines.append(_retention_note(job))
            return "\n".join(line for line in lines if line)
        lines = []
        for message in run.messages:
            lines.append(message if isinstance(message, str) else "")
        if run.polling_stopped and run.unknown_jobs:
            lines.append(
                tr(
                    "GeoLens didn't answer, so the Jobs panel stopped "
                    "checking these jobs. See them in GeoLens."
                )
            )
        outcome = run.outcome
        if outcome is not None:
            for message in outcome.messages:
                where = f" [{message.layer}]" if message.layer else ""
                lines.append(f"{message.code}{where}: {message.message}")
            for dataset in outcome.datasets:
                if reason := dataset.explanation:
                    lines.append(f"{dataset.name}: {reason}")
                if dataset.job_failed:
                    lines.append(publish_run.failure_fix(dataset.cancelled))
        lines += [_retention_note(job) for job in run.jobs.values()]
        if outcome is not None:
            if outcome.error is not None:
                lines.append(str(outcome.error))
        return "\n".join(line for line in lines if line) or tr("No messages.")

    def show_messages(self):
        run, job = self.selected()
        if run is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("GeoLens job messages"))
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit(self.messages_text(run, job))
        text.setReadOnly(True)
        text.setAccessibleName(tr("Messages"))
        layout.addWidget(text)
        layout.addWidget(_close_box(dialog))
        dialog.resize(520, 320)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()
        return dialog

    def show_result(self):
        run, _job = self.selected()
        if run is None or run.card is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("Publish result"))
        layout = QVBoxLayout(dialog)
        layout.addWidget(ResultCard(run.card))
        layout.addWidget(_close_box(dialog))
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()
        return dialog

    def cleanup(self):
        self.timer.stop()
        for run in self.runs:
            if run.task is not None:
                run.task.cancel()
