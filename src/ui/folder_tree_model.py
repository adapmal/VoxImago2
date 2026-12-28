"""Árvore de navegação: combina a listagem assíncrona do Qt com destinos da fila."""
import os

from PyQt6.QtCore import QModelIndex, Qt
from PyQt6.QtGui import QStandardItem, QStandardItemModel


def path_key(path):
    return os.path.normcase(os.path.normpath(path))


class _FolderItem(QStandardItem):
    """Ordena nomes de pasta sem diferenciar maiúsculas de minúsculas."""

    def __lt__(self, other):
        if isinstance(other, QStandardItem):
            return (self.text() or '').casefold() < (other.text() or '').casefold()
        return super().__lt__(other)


class FolderTreeModel(QStandardItemModel):
    """Um nó por caminho; quando a pasta chega ao disco, o mesmo nó continua selecionado."""

    def __init__(self, source, root, folder_icon, parent):
        super().__init__(parent)
        self.source = source
        self.folder_icon = folder_icon
        self.pending = {}
        self._nodes = {}
        self._opened = set()
        self.set_root(root)
        source.directoryLoaded.connect(self._refresh_loaded)
        source.rowsInserted.connect(self._rows_changed)
        source.rowsRemoved.connect(self._rows_changed)
        source.layoutChanged.connect(self._refresh_arrows)

    def set_root(self, root):
        self._nodes.clear()
        self._opened.clear()
        self.pending.clear()
        self.clear()
        self.root = os.path.normpath(root)
        self._nodes[path_key(root)] = self.invisibleRootItem()
        self.open_folder(QModelIndex())

    def filePath(self, index):
        return index.data(Qt.ItemDataRole.UserRole) if index.isValid() else self.root

    def hasChildren(self, parent=QModelIndex()):
        if super().hasChildren(parent):
            return True
        path = self.filePath(parent)
        if path_key(path) in self.source._known_parent_folders:
            return True
        source_idx = self.source.index(path)
        return source_idx.isValid() and self.source.rowCount(source_idx) > 0

    def _refresh_arrows(self):
        self.layoutAboutToBeChanged.emit()
        self.layoutChanged.emit()

    def _pending_children_for(self, parent_path, pending_map=None):
        """Inclui filhos pendentes diretos e ancestrais imediatos de pendentes aninhados."""
        source_map = self.pending if pending_map is None else pending_map
        norm_parent = os.path.normpath(parent_path)
        prefix = path_key(norm_parent).rstrip(os.sep) + os.sep
        children = {}
        for p_key, p_path in source_map.items():
            if not p_key.startswith(prefix):
                continue
            rel = os.path.relpath(p_path, norm_parent)
            first = rel.split(os.sep, 1)[0]
            if not first or first == '.':
                continue
            child_path = os.path.normpath(os.path.join(norm_parent, first))
            children.setdefault(path_key(child_path), child_path)
        return children

    def _has_pending_descendant(self, key, pending_map=None):
        source_map = self.pending if pending_map is None else pending_map
        prefix = key.rstrip(os.sep) + os.sep
        return any(p_key.startswith(prefix) for p_key in source_map)

    def _add(self, path, parent):
        key = path_key(path)
        if key not in self._nodes:
            node = _FolderItem(self.folder_icon, os.path.basename(path))
            node.setEditable(False)
            node.setData(path, Qt.ItemDataRole.UserRole)
            self._nodes[key] = node
            parent.appendRow(node)
        return self._nodes[key]

    def index_for_path(self, path):
        path = os.path.normpath(path)
        key = path_key(path)
        if key not in self._nodes:
            if not key.startswith(path_key(self.root).rstrip(os.sep) + os.sep):
                return QModelIndex()
            if (key not in self.pending
                    and not self._has_pending_descendant(key)
                    and not self.source.index(path).isValid()):
                return QModelIndex()
            parent_path = os.path.dirname(path)
            self.index_for_path(parent_path)
            parent = self._nodes.get(path_key(parent_path))
            if parent is None:
                return QModelIndex()
            self._add(path, parent)
            parent.sortChildren(0)
        return self._nodes[key].index()

    def open_folder(self, index):
        path = self.filePath(index)
        self._opened.add(path_key(path))
        self._refresh_loaded(path)

    def opened_paths(self):
        return tuple(self._opened)

    def _rows_changed(self, parent, first, last):
        if parent.isValid():
            self._refresh_loaded(self.source.filePath(parent))

    def _forget(self, node):
        for row in range(node.rowCount()):
            self._forget(node.child(row))
        key = path_key(node.data(Qt.ItemDataRole.UserRole))
        self._opened.discard(key)
        self._nodes.pop(key, None)

    def _refresh_loaded(self, path):
        key = path_key(path)
        if key not in self._opened or key not in self._nodes:
            return
        parent = self._nodes[key]
        source_idx = self.source.index(path)
        children = self._pending_children_for(path)
        disk_children = {}
        if source_idx.isValid():
            if self.source.canFetchMore(source_idx):
                self.source.fetchMore(source_idx)
            for row in range(self.source.rowCount(source_idx)):
                child = os.path.normpath(self.source.filePath(self.source.index(row, 0, source_idx)))
                c_key = path_key(child)
                children[c_key] = child
                disk_children[c_key] = child
        for row in reversed(range(parent.rowCount())):
            node = parent.child(row)
            if path_key(node.data(Qt.ItemDataRole.UserRole)) not in children:
                self._forget(node)
                parent.removeRow(row)
        changed = False
        for child_key, child in children.items():
            if child_key not in self._nodes:
                self._add(child, parent)
                changed = True
            elif child_key in disk_children:
                real_path = disk_children[child_key]
                real_name = os.path.basename(real_path)
                node = self._nodes[child_key]
                if node.text() != real_name:
                    node.setText(real_name)
                    changed = True
                if node.data(Qt.ItemDataRole.UserRole) != real_path:
                    node.setData(real_path, Qt.ItemDataRole.UserRole)
        if changed:
            parent.sortChildren(0)

    def set_pending(self, paths):
        root_prefix = path_key(self.root).rstrip(os.sep) + os.sep
        fresh = {path_key(p): os.path.normpath(p) for p in paths
                 if path_key(p).startswith(root_prefix)}
        changed = self.pending.keys() ^ fresh.keys()
        previous = self.pending
        self.pending = fresh
        dirty_parents = {}
        for key in sorted(changed, key=len):
            path = fresh.get(key) or previous[key]
            if key in fresh:
                existed = key in self._nodes
                idx = self.index_for_path(path)
                if idx.isValid():
                    node = self.itemFromIndex(idx)
                    node.setToolTip('Pasta em fila — destino de movimentos agendados.')
                    if not existed:
                        parent_node = node.parent() or self.invisibleRootItem()
                        dirty_parents[id(parent_node)] = parent_node
            elif key in self._nodes:
                node = self._nodes[key]
                node.setToolTip('')
                if not self.source.index(path).isValid() and not self._has_pending_descendant(key, fresh):
                    parent = node.parent() or self.invisibleRootItem()
                    row = node.row()
                    self._forget(node)
                    parent.removeRow(row)
                    # Se o pai agora ficou vazio e não existe no disco nem é pendente, limpar cadeia órfã
                    while parent is not self.invisibleRootItem() and parent.rowCount() == 0:
                        p_path = parent.data(Qt.ItemDataRole.UserRole)
                        p_key = path_key(p_path)
                        if (p_key in fresh
                                or self.source.index(p_path).isValid()
                                or self._has_pending_descendant(p_key, fresh)):
                            break
                        grandparent = parent.parent() or self.invisibleRootItem()
                        p_row = parent.row()
                        self._forget(parent)
                        grandparent.removeRow(p_row)
                        parent = grandparent
            if key in self._opened:
                self._refresh_loaded(path)
        for parent in dirty_parents.values():
            parent.sortChildren(0)
