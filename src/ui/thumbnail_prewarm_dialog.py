"""Dialogo 'Preparar miniaturas desta pasta' — pre-aquecimento cancelavel do cache proprio."""

from __future__ import annotations

import os
from PyQt6.QtCore import QThread, QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from src.services.thumbnail_prewarm import FolderThumbnailPrewarmWorker
from src.services.thumbnail_service import (
    THUMBNAIL_MODE_AUTO,
    THUMBNAIL_MODE_CLOUD_ONLY,
    THUMBNAIL_MODE_LOCAL_ONLY,
    THUMBNAIL_MODE_PREFER_CLOUD,
    normalize_thumbnail_mode,
)
from src.utils.config_manager import ConfigManager


class ThumbnailPrewarmDialog(QDialog):
    def __init__(
        self,
        folder_path: str,
        *,
        parent=None,
        db_name: str | None = None,
        thumbnail_service=None,
        drive_service=None,
    ):
        super().__init__(parent)
        self.folder_path = os.path.normpath(folder_path)
        self.db_name = db_name
        self.thumbnail_service = thumbnail_service
        self.drive_service = drive_service
        self.config_mgr = ConfigManager()

        self._thread: QThread | None = None
        self._worker: FolderThumbnailPrewarmWorker | None = None
        self._running = False
        self._close_after_cancel = False

        folder_name = os.path.basename(self.folder_path) or self.folder_path
        self.setWindowTitle(f'Preparar miniaturas — {folder_name}')
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel(
            'Abastece apenas o <b>cache próprio do VoxImago</b> (independente do Windows). '
            'Miniaturas já salvas são preservadas e arquivos somente-online buscam a prévia '
            'pronta do Google Drive sem baixar os originais.'
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.path_label = QLabel(self.folder_path)
        self.path_label.setWordWrap(True)
        form.addRow('Pasta:', self.path_label)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem(
            'Automático (local se residente confirmado · nuvem se somente-online)',
            THUMBNAIL_MODE_AUTO,
        )
        self.mode_combo.addItem(
            'Somente miniaturas da nuvem (nunca abre originais — ideal p/ Google Drive Desktop)',
            THUMBNAIL_MODE_CLOUD_ONLY,
        )
        self.mode_combo.addItem(
            'Preferir nuvem (recorre ao local apenas se residente confirmado)',
            THUMBNAIL_MODE_PREFER_CLOUD,
        )
        self.mode_combo.addItem(
            'Somente geração local (pular somente-online)',
            THUMBNAIL_MODE_LOCAL_ONLY,
        )
        current_mode = normalize_thumbnail_mode(self.config_mgr.get('thumbnail_mode', THUMBNAIL_MODE_AUTO))
        idx = self.mode_combo.findData(current_mode)
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)
        form.addRow('Origem das miniaturas:', self.mode_combo)
        layout.addLayout(form)

        # Subpastas opcionais, DESMARCADAS inicialmente (conforme recomendacao da auditoria).
        self.subfolders_cb = QCheckBox('Incluir subpastas')
        self.subfolders_cb.setChecked(False)
        layout.addWidget(self.subfolders_cb)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel('Pronto para preparar as miniaturas ausentes desta pasta.')
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.counters_label = QLabel(self._format_counters({}))
        self.counters_label.setWordWrap(True)
        self.counters_label.setStyleSheet(
            'background-color: #252525; color: #EAEAEA; border: 1px solid #444; '
            'border-radius: 4px; padding: 8px;'
        )
        layout.addWidget(self.counters_label)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton('⚡ Iniciar preparação')
        self.cancel_btn = QPushButton('Cancelar')
        self.cancel_btn.setEnabled(False)
        self.close_btn = QPushButton('Fechar')

        self.start_btn.clicked.connect(self._start)
        self.cancel_btn.clicked.connect(self._cancel)
        self.close_btn.clicked.connect(self.accept)

        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.cancel_btn)
        buttons.addStretch()
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)

    @staticmethod
    def _format_counters(stats: dict) -> str:
        total = int(stats.get('total', 0) or 0)
        done = int(stats.get('done', 0) or 0)
        cached = int(stats.get('cached', 0) or 0)
        local_gen = int(stats.get('generated_local', 0) or 0)
        cloud_dl = int(stats.get('downloaded_cloud', 0) or 0)
        online_unavail = int(stats.get('unavailable_online_only', 0) or 0)
        failed = int(stats.get('failed', 0) or 0)
        return (
            f'<b>Progresso:</b> {done:,} / {total:,}<br>'
            f'• Já existentes no cache: <b>{cached:,}</b><br>'
            f'• Geradas localmente: <b>{local_gen:,}</b><br>'
            f'• Baixadas da nuvem (Drive): <b>{cloud_dl:,}</b><br>'
            f'• Somente online / sem miniatura: <b>{online_unavail:,}</b><br>'
            f'• Falhas: <b>{failed:,}</b>'
        )

    def _set_running_ui(self, running: bool) -> None:
        self._running = running
        self.start_btn.setEnabled(not running)
        self.mode_combo.setEnabled(not running)
        self.subfolders_cb.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self.close_btn.setEnabled(not running)

    def _start(self) -> None:
        if self._running:
            return
        self._close_after_cancel = False
        self._set_running_ui(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setText('Iniciando preparação...')
        self.counters_label.setText(self._format_counters({}))

        mode = self.mode_combo.currentData() or THUMBNAIL_MODE_AUTO
        drive_id = None
        try:
            drive_id = self.config_mgr.get_current_drive_id()
        except Exception:
            drive_id = None

        self._thread = QThread(self)
        self._worker = FolderThumbnailPrewarmWorker(
            self.folder_path,
            db_name=self.db_name,
            thumbnail_service=self.thumbnail_service,
            service=self.drive_service,
            drive_id=drive_id,
            mode=mode,
            include_subfolders=self.subfolders_cb.isChecked(),
        )
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._thread.start()

    def _cancel(self) -> None:
        if self._worker is not None:
            self.cancel_btn.setEnabled(False)
            self.status_label.setText('Cancelando... preservando miniaturas já concluídas.')
            self._worker.cancel()

    def _cleanup_thread(self) -> bool:
        if self._thread is not None:
            self._thread.quit()
            if not self._thread.wait(1500):
                return False
            if self._worker is not None:
                self._worker.deleteLater()
            self._thread.deleteLater()
        self._thread = None
        self._worker = None
        self._set_running_ui(False)
        return True

    def _on_progress(self, stats: dict, message: str) -> None:
        total = int(stats.get('total', 0) or 0)
        done = int(stats.get('done', 0) or 0)
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(done, total))
        else:
            self.progress_bar.setRange(0, 0)
        self.status_label.setText(message)
        self.counters_label.setText(self._format_counters(stats))

    def _on_finished(self, stats: dict) -> None:
        if not self._cleanup_thread():
            QTimer.singleShot(100, lambda: self._on_finished(stats))
            return
        total = int(stats.get('total', 0) or 0)
        done = int(stats.get('done', 0) or 0)
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(done if total > 0 else 1)
        self.counters_label.setText(self._format_counters(stats))
        if stats.get('cancelled'):
            self.status_label.setText(
                'Preparação cancelada. Todas as miniaturas concluídas permanecem salvas no cache do VoxImago.'
            )
        else:
            self.status_label.setText('Preparação concluída!')

        parent = self.parent()
        if parent is not None and hasattr(parent, 'file_list_view') and parent.file_list_view:
            try:
                parent.file_list_view.viewport().update()
            except Exception:
                pass

        if self._close_after_cancel:
            self._close_after_cancel = False
            super().done(QDialog.DialogCode.Rejected)

    def _on_failed(self, message: str) -> None:
        if not self._cleanup_thread():
            QTimer.singleShot(100, lambda: self._on_failed(message))
            return
        self.progress_bar.setRange(0, 100)
        self.status_label.setText(f'Interrompido com erro: {message}')
        if self._close_after_cancel:
            self._close_after_cancel = False
            super().done(QDialog.DialogCode.Rejected)
            return
        QMessageBox.warning(self, 'Erro ao preparar miniaturas', message)

    def reject(self):
        if self._running:
            self._close_after_cancel = True
            self._cancel()
            return
        super().reject()

    def done(self, result: int):
        if self._running:
            self._close_after_cancel = True
            self._cancel()
            return
        super().done(result)

    def closeEvent(self, event):
        if self._running:
            self._close_after_cancel = True
            self._cancel()
            event.ignore()
            return
        super().closeEvent(event)
