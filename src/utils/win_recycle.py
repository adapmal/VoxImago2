"""Envio exclusivo para a Lixeira do Windows via COM IFileOperation + IFileOperationProgressSink.

Garantias de segurança (baseadas nos headers oficiais do Windows SDK ShObjIdl_core.h / shellapi.h):
1. Política explícita de reciclagem: FOFX_RECYCLEONDELETE + FOFX_ADDUNDORECORD + FOFX_EARLYFAILURE
   com supressão de UI modal (FOF_NO_UI), sem jamais cair em SHFileOperationW ou os.remove().
2. Bloqueio ANTES da exclusão (PreDeleteItem): verifica TSF_DELETE_RECYCLE_IF_POSSIBLE (0x80).
   Se o Windows sinalizar que o item (ou qualquer subitem) seria excluído definitivamente
   (ex.: caminho >= 260 chars, pasta com filho profundo, Lixeira desativada ou volume incompatível),
   retorna COPYENGINE_E_USER_CANCELLED (0x80270000) antes de tocar no arquivo.
3. Confirmação POR ITEM após a operação (PostDeleteItem): exige hrDelete >= 0,
   TSF_DELETE_RECYCLE_IF_POSSIBLE presente e ponteiro IShellItem psiNewlyCreated não nulo
   (com caminho válido na Lixeira), distinguindo reciclagem confirmada de exclusão definitiva.
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import uuid
from ctypes import wintypes

from src.utils.exif_utils import strip_win_long_path_prefix, win_long_path

HRESULT = ctypes.c_long

S_OK = 0
S_FALSE = 1
E_NOINTERFACE = -2147467262           # 0x80004002
E_POINTER = -2147467261               # 0x80004003
E_FAIL = -2147467259                  # 0x80004005
RPC_E_CHANGED_MODE = -2147417850      # 0x80010106
COPYENGINE_E_USER_CANCELLED = -2144927744  # 0x80270000
COPYENGINE_S_PENDING = 0x00270003

CLSCTX_ALL = 23
COINIT_APARTMENTTHREADED = 0x2
COINIT_DISABLE_OLE1DDE = 0x4

# shellapi.h
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMMKDIR = 0x0200
FOF_NOERRORUI = 0x0400
FOF_NO_UI = FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_NOCONFIRMMKDIR

# ShObjIdl_core.h
FOFX_RECYCLEONDELETE = 0x00080000
FOFX_EARLYFAILURE = 0x00100000
FOFX_ADDUNDORECORD = 0x20000000
TSF_DELETE_RECYCLE_IF_POSSIBLE = 0x80

SIGDN_DESKTOPABSOLUTEPARSING = -2147319808  # 0x80028000
SIGDN_FILESYSPATH = -2147123200             # 0x80058000


class _GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', wintypes.DWORD),
        ('Data2', wintypes.WORD),
        ('Data3', wintypes.WORD),
        ('Data4', ctypes.c_ubyte * 8),
    ]

    def __eq__(self, other):
        return isinstance(other, _GUID) and bytes(self) == bytes(other)


def _guid(value: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(value).bytes_le)


_IID_IUnknown = _guid('00000000-0000-0000-C000-000000000046')
_CLSID_FileOperation = _guid('3ad05575-8857-4850-9277-11b85bdb8e09')
_IID_IFileOperation = _guid('947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8')
_IID_IFileOperationProgressSink = _guid('04b0f1a7-9490-44bc-96e1-4296a31252e2')
_IID_IShellItem = _guid('43826d1e-e718-42ee-bc55-a1e261c37bfe')

if os.name == 'nt':
    _WINFUNCTYPE = ctypes.WINFUNCTYPE
else:
    _WINFUNCTYPE = ctypes.CFUNCTYPE

_QI_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
_ADDREF_FN = _WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
_RELEASE_FN = _WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
_START_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p)
_FINISH_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, HRESULT)
_PRERENAME_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR)
_POSTRENAME_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, HRESULT, ctypes.c_void_p)
_PREMOVE_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPCWSTR)
_POSTMOVE_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPCWSTR, HRESULT, ctypes.c_void_p)
_PRECOPY_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPCWSTR)
_POSTCOPY_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPCWSTR, HRESULT, ctypes.c_void_p)
_PREDELETE_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
_POSTDELETE_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, HRESULT, ctypes.c_void_p)
_PRENEW_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR)
_POSTNEW_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, HRESULT, ctypes.c_void_p)
_PROGRESS_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.UINT, wintypes.UINT)
_TIMER_FN = _WINFUNCTYPE(HRESULT, ctypes.c_void_p)


# Layout oficial de IFileOperationProgressSinkVtbl (19 slots, ShObjIdl_core.h)
class _SinkVtbl(ctypes.Structure):
    _fields_ = [
        ('QueryInterface', _QI_FN),
        ('AddRef', _ADDREF_FN),
        ('Release', _RELEASE_FN),
        ('StartOperations', _START_FN),
        ('FinishOperations', _FINISH_FN),
        ('PreRenameItem', _PRERENAME_FN),
        ('PostRenameItem', _POSTRENAME_FN),
        ('PreMoveItem', _PREMOVE_FN),
        ('PostMoveItem', _POSTMOVE_FN),
        ('PreCopyItem', _PRECOPY_FN),
        ('PostCopyItem', _POSTCOPY_FN),
        ('PreDeleteItem', _PREDELETE_FN),
        ('PostDeleteItem', _POSTDELETE_FN),
        ('PreNewItem', _PRENEW_FN),
        ('PostNewItem', _POSTNEW_FN),
        ('UpdateProgress', _PROGRESS_FN),
        ('ResetTimer', _TIMER_FN),
        ('PauseTimer', _TIMER_FN),
        ('ResumeTimer', _TIMER_FN),
    ]


class _SinkObj(ctypes.Structure):
    _fields_ = [('lpVtbl', ctypes.POINTER(_SinkVtbl))]


def win_short_path(path: str) -> str | None:
    """Resolve caminho curto 8.3 no Windows usando prefixo estendido \\\\?\\ (somente metadados)."""
    if os.name != 'nt':
        return None
    try:
        clean_in = strip_win_long_path_prefix(str(path))
        clean = strip_win_long_path_prefix(os.path.abspath(win_long_path(clean_in)))
        lp = ('\\\\?\\UNC\\' + clean[2:]) if clean.startswith('\\\\') else ('\\\\?\\' + clean)
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        get_short = k32.GetShortPathNameW
        get_short.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        get_short.restype = wintypes.DWORD
        buf_size = get_short(lp, None, 0)
        if not buf_size:
            return None
        buf = ctypes.create_unicode_buffer(buf_size)
        written = get_short(lp, buf, buf_size)
        if not written or written >= buf_size:
            return None
        return strip_win_long_path_prefix(buf.value)
    except Exception:
        return None


def _default_recycle_flags() -> int:
    flags = FOF_NO_UI | FOFX_EARLYFAILURE
    try:
        ver = sys.getwindowsversion()
        win8_or_newer = (ver.major, ver.minor) >= (6, 2)
    except Exception:
        win8_or_newer = True
    if win8_or_newer:
        flags |= FOFX_RECYCLEONDELETE | FOFX_ADDUNDORECORD
    else:
        flags |= FOF_ALLOWUNDO
    return flags


def _get_com_dlls():
    ole32 = ctypes.WinDLL('ole32', use_last_error=True)
    shell32 = ctypes.WinDLL('shell32', use_last_error=True)

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = HRESULT
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = HRESULT
    return ole32, shell32


def _release_com(ptr: ctypes.c_void_p | None) -> None:
    if ptr and ptr.value:
        vt = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        rel = _WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vt[2])
        rel(ptr)


def _shell_item_display_name(psi_ptr, ole32) -> str | None:
    if not psi_ptr:
        return None
    vt = ctypes.cast(psi_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    # IShellItemVtbl slot 5: GetDisplayName(SIGDN, LPWSTR*)
    get_name = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(vt[5])
    for sigdn in (SIGDN_FILESYSPATH, SIGDN_DESKTOPABSOLUTEPARSING):
        out = ctypes.c_void_p()
        hr = get_name(psi_ptr, sigdn, ctypes.byref(out))
        if hr >= 0 and out.value:
            try:
                text = ctypes.wstring_at(out.value)
                if text:
                    return text
            finally:
                ole32.CoTaskMemFree(out.value)
    return None


class _RecycleProgressSink:
    """Sink COM que exige TSF_DELETE_RECYCLE_IF_POSSIBLE antes e psiNewlyCreated após."""

    def __init__(self, ole32):
        self._ole32 = ole32
        self.refcount = 1
        self.pre_delete_flags: list[int] = []
        self.post_delete_events: list[dict] = []
        self.recycled_paths: list[str] = []
        self.blocked_permanent = False
        self.failed_or_unrecycled = False

        # Mantém referências fortes aos callbacks durante todo o ciclo de vida do IFileOperation.
        self._callbacks = [
            _QI_FN(self._qi),
            _ADDREF_FN(self._addref),
            _RELEASE_FN(self._release),
            _START_FN(lambda this: S_OK),
            _FINISH_FN(lambda this, hr: S_OK),
            _PRERENAME_FN(lambda *a: S_OK),
            _POSTRENAME_FN(lambda *a: S_OK),
            _PREMOVE_FN(lambda *a: S_OK),
            _POSTMOVE_FN(lambda *a: S_OK),
            _PRECOPY_FN(lambda *a: S_OK),
            _POSTCOPY_FN(lambda *a: S_OK),
            _PREDELETE_FN(self._pre_delete),
            _POSTDELETE_FN(self._post_delete),
            _PRENEW_FN(lambda *a: S_OK),
            _POSTNEW_FN(lambda *a: S_OK),
            _PROGRESS_FN(lambda *a: S_OK),
            _TIMER_FN(lambda *a: S_OK),
            _TIMER_FN(lambda *a: S_OK),
            _TIMER_FN(lambda *a: S_OK),
        ]
        self.vtbl = _SinkVtbl(*self._callbacks)
        self.obj = _SinkObj(ctypes.pointer(self.vtbl))

    def _qi(self, this, riid, ppv):
        try:
            if not riid or not ppv:
                return E_POINTER
            if riid.contents == _IID_IUnknown or riid.contents == _IID_IFileOperationProgressSink:
                ppv[0] = this
                self.refcount += 1
                return S_OK
            ppv[0] = 0
            return E_NOINTERFACE
        except Exception:
            return E_FAIL

    def _addref(self, this):
        self.refcount += 1
        return self.refcount

    def _release(self, this):
        self.refcount -= 1
        return self.refcount

    def _pre_delete(self, this, flags, psi_item):
        try:
            flags_int = int(flags)
            self.pre_delete_flags.append(flags_int)
            if not (flags_int & TSF_DELETE_RECYCLE_IF_POSSIBLE):
                self.blocked_permanent = True
                return COPYENGINE_E_USER_CANCELLED
            return S_OK
        except Exception:
            self.blocked_permanent = True
            return COPYENGINE_E_USER_CANCELLED

    def _post_delete(self, this, flags, psi_item, hr_delete, psi_newly_created):
        try:
            flags_int = int(flags)
            hr_int = int(hr_delete)
            recycled_path = (
                _shell_item_display_name(psi_newly_created, self._ole32)
                if (hr_int >= 0 and psi_newly_created)
                else None
            )
            self.post_delete_events.append({
                'flags': flags_int,
                'hr': hr_int,
                'has_recycled_item': bool(psi_newly_created),
                'recycled_path': recycled_path,
            })
            if hr_int < 0 or not (flags_int & TSF_DELETE_RECYCLE_IF_POSSIBLE):
                self.failed_or_unrecycled = True
            elif hr_int == COPYENGINE_S_PENDING:
                # Item pai pendente de subitens: a conclusão depende dos subitens.
                pass
            elif not psi_newly_created or not recycled_path:
                self.failed_or_unrecycled = True
            else:
                self.recycled_paths.append(recycled_path)
            return S_OK
        except Exception:
            self.failed_or_unrecycled = True
            return E_FAIL


def _query_any_operations_aborted(get_aborted, fop) -> tuple[int, bool | None]:
    """Consulta IFileOperation::GetAnyOperationsAborted com fail-closed em erro."""
    aborted = wintypes.BOOL(True)
    hr = int(get_aborted(fop, ctypes.byref(aborted)))
    if hr < 0:
        return hr, None
    return hr, bool(aborted.value)


def recycle_via_ifileoperation(
    path: str,
    *,
    operation_flags: int | None = None,
    _allow_thread_fallback: bool = True,
) -> dict:
    """Move um arquivo ou pasta para a Lixeira do Windows via IFileOperation.

    Retorna um dicionário estruturado com ``ok`` (True apenas quando a reciclagem
    foi autorizada em PreDeleteItem e confirmada por psiNewlyCreated em PostDeleteItem).
    Nunca executa exclusão definitiva nem recorre a SHFileOperationW/os.remove.
    """
    result = {
        'ok': False,
        'recycled_path': None,
        'recycled_paths': [],
        'pre_delete_flags': [],
        'post_delete_events': [],
        'blocked_permanent': False,
        'aborted': False,
        'aborted_hresult': None,
        'hresult': None,
        'error': '',
    }
    if os.name != 'nt':
        result['error'] = 'IFileOperation disponível apenas no Windows.'
        return result
    if not path:
        result['error'] = 'Caminho vazio.'
        return result

    clean_input = strip_win_long_path_prefix(str(path))
    if not clean_input:
        result['error'] = 'Caminho vazio.'
        return result
    abs_path = strip_win_long_path_prefix(os.path.abspath(win_long_path(clean_input)))
    lp = win_long_path(abs_path)
    if not os.path.exists(lp):
        result['error'] = 'Origem não encontrada.'
        return result
    if abs_path.startswith('\\\\'):
        result['blocked_permanent'] = True
        result['error'] = 'Caminho de rede (UNC) não possui Lixeira local do Windows; bloqueado.'
        return result

    ole32, shell32 = _get_com_dlls()
    hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)
    if hr_init == RPC_E_CHANGED_MODE and _allow_thread_fallback:
        box: list[dict] = []
        worker = threading.Thread(
            target=lambda: box.append(
                recycle_via_ifileoperation(
                    abs_path,
                    operation_flags=operation_flags,
                    _allow_thread_fallback=False,
                )
            ),
            daemon=True,
        )
        worker.start()
        worker.join()
        return box[0] if box else {**result, 'error': 'Falha na thread STA de reciclagem.'}
    if hr_init not in (S_OK, S_FALSE):
        result['hresult'] = int(hr_init)
        result['error'] = f'CoInitializeEx falhou (0x{hr_init & 0xFFFFFFFF:08X}).'
        return result

    fop = ctypes.c_void_p()
    item = ctypes.c_void_p()
    sink = _RecycleProgressSink(ole32)
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(_CLSID_FileOperation),
            None,
            CLSCTX_ALL,
            ctypes.byref(_IID_IFileOperation),
            ctypes.byref(fop),
        )
        if hr < 0 or not fop.value:
            result['hresult'] = int(hr)
            result['error'] = f'CoCreateInstance(IFileOperation) falhou (0x{hr & 0xFFFFFFFF:08X}).'
            return result

        # Slots oficiais de IFileOperationVtbl (ShObjIdl_core.h):
        # 5=SetOperationFlags, 18=DeleteItem, 21=PerformOperations, 22=GetAnyOperationsAborted
        vt = ctypes.cast(fop, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        set_flags = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.DWORD)(vt[5])
        delete_item = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(vt[18])
        perform_ops = _WINFUNCTYPE(HRESULT, ctypes.c_void_p)(vt[21])
        get_aborted = _WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL))(vt[22])

        flags = _default_recycle_flags() if operation_flags is None else int(operation_flags)
        hr = set_flags(fop, flags)
        if hr < 0:
            result['hresult'] = int(hr)
            result['error'] = f'SetOperationFlags falhou (0x{hr & 0xFFFFFFFF:08X}).'
            return result

        # Tenta criar IShellItem pelo caminho limpo; se falhar em caminho longo (ex.: LongPathsEnabled=0),
        # tenta o caminho curto 8.3 apenas para construir o IShellItem (ainda protegido por PreDeleteItem).
        candidates = [abs_path]
        if len(abs_path) >= 248:
            short_p = win_short_path(abs_path)
            if short_p and short_p != abs_path:
                candidates.append(short_p)
        hr_item = E_FAIL
        for cand in candidates:
            hr_item = shell32.SHCreateItemFromParsingName(
                cand,
                None,
                ctypes.byref(_IID_IShellItem),
                ctypes.byref(item),
            )
            if hr_item >= 0 and item.value:
                break
        if hr_item < 0 or not item.value:
            result['hresult'] = int(hr_item)
            result['error'] = f'SHCreateItemFromParsingName falhou (0x{hr_item & 0xFFFFFFFF:08X}).'
            return result

        hr = delete_item(fop, item, ctypes.byref(sink.obj))
        if hr < 0:
            result['hresult'] = int(hr)
            result['error'] = f'DeleteItem falhou (0x{hr & 0xFFFFFFFF:08X}).'
            return result

        hr_perf = perform_ops(fop)
        hr_aborted, aborted_state = _query_any_operations_aborted(get_aborted, fop)
        aborted_check_failed = hr_aborted < 0 or aborted_state is None

        result['hresult'] = int(hr_perf)
        result['aborted_hresult'] = int(hr_aborted)
        result['aborted'] = None if aborted_check_failed else bool(aborted_state)
        result['pre_delete_flags'] = list(sink.pre_delete_flags)
        result['post_delete_events'] = list(sink.post_delete_events)
        result['recycled_paths'] = list(sink.recycled_paths)
        result['recycled_path'] = sink.recycled_paths[0] if sink.recycled_paths else None
        result['blocked_permanent'] = sink.blocked_permanent

        confirmed = (
            hr_perf >= 0
            and not aborted_check_failed
            and aborted_state is False
            and len(sink.pre_delete_flags) >= 1
            and not sink.blocked_permanent
            and not sink.failed_or_unrecycled
            and len(sink.recycled_paths) >= 1
            and not os.path.exists(lp)
        )
        result['ok'] = confirmed
        if not confirmed:
            if sink.blocked_permanent:
                result['error'] = 'Reciclagem indisponível; exclusão definitiva bloqueada antes da remoção.'
            elif aborted_check_failed:
                result['error'] = (
                    f'Não foi possível confirmar GetAnyOperationsAborted '
                    f'(0x{hr_aborted & 0xFFFFFFFF:08X}); confira a Lixeira sem repetir automaticamente.'
                )
            elif not sink.recycled_paths:
                result['error'] = 'Lixeira não confirmou item reciclado (psiNewlyCreated ausente).'
            elif hr_perf < 0 or aborted_state:
                result['error'] = f'Operação da Lixeira interrompida (0x{hr_perf & 0xFFFFFFFF:08X}).'
            else:
                result['error'] = 'Origem ainda presente após a operação.'
        return result
    except Exception as exc:
        result['error'] = str(exc)
        return result
    finally:
        # Libera objetos COM antes de destruir `sink` (mantendo callbacks válidos até fop->Release).
        _release_com(item)
        _release_com(fop)
        ole32.CoUninitialize()
