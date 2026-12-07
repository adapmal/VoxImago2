"""Regras determinísticas de nomes; não consulta nem altera arquivos locais."""
import ntpath
import unicodedata

from src.utils.path_validation import (
    INVALID_WINDOWS_NAME_CHARS,
    RESERVED_WINDOWS_NAMES,
    validate_path_component,
)


def name_key(name):
    return unicodedata.normalize('NFC', name).casefold()


def numbered_name(name, occupied):
    stem, extension = ntpath.splitext(name)
    number = 0
    while name_key(f'{stem}_{number}{extension}') in occupied:
        number += 1
    result = f'{stem}_{number}{extension}'
    occupied.add(name_key(result))
    return result


def safe_windows_name(name):
    valid, _ = validate_path_component(name)
    return valid and len(name) <= 240


def _replace_invalid_chars(text: str, replacement: str = '-') -> str:
    return ''.join(
        replacement if (ch in INVALID_WINDOWS_NAME_CHARS or ord(ch) < 32) else ch
        for ch in text
    )


def _neutralize_reserved_prefix(stem: str) -> str:
    """Neutraliza nomes reservados do Windows no primeiro segmento antes do ponto (ex.: NUL.foto -> NUL_.foto)."""
    head, dot, tail = stem.partition('.')
    if head.strip().upper() in RESERVED_WINDOWS_NAMES:
        return f'{head.rstrip()}_{dot}{tail}'
    return stem


def sanitize_windows_name(name: str, *, is_file: bool = False, fallback: str = 'item', max_len: int = 240) -> str:
    """Converte um nome do Drive em nome válido no Windows mantendo-o inalterado se já for seguro.

    - Substitui caracteres proibidos no Windows (``<>:"/\\|?*`` e controle) por ``-``.
    - Remove espaços nas extremidades e pontos finais proibidos pelo Windows.
    - Evita nomes reservados (``CON``, ``PRN``, ``AUX``, ``NUL``, ``COM1``..``LPT9``), inclusive
      em nomes com múltiplos pontos como ``NUL.foto.jpg``.
    - Respeita ``max_len`` preservando a extensão quando ``is_file=True``.
    """
    if isinstance(name, str) and safe_windows_name(name) and len(name) <= max_len:
        return name

    raw = str(name or '')
    trimmed_raw = raw.strip().rstrip(' .')
    if is_file:
        stem, dot, ext = trimmed_raw.rpartition('.')
        # Só trata como extensão quando há base e extensão curta sem separadores
        if dot and stem and ext and len(ext) <= 15 and not any(ch in ext for ch in (' ', '/', '\\')):
            clean_ext = _replace_invalid_chars(ext).strip(' .')
            clean_stem = _replace_invalid_chars(stem).strip().rstrip(' .')
        else:
            clean_stem = _replace_invalid_chars(trimmed_raw).strip().rstrip(' .')
            clean_ext = ''
    else:
        clean_stem = _replace_invalid_chars(trimmed_raw).strip().rstrip(' .')
        clean_ext = ''

    if not clean_stem or clean_stem in ('.', '..'):
        clean_stem = fallback

    # Nomes reservados do Windows são comparados pelo trecho antes do primeiro ponto.
    clean_stem = _neutralize_reserved_prefix(clean_stem)

    ext_suffix = f'.{clean_ext}' if clean_ext else ''
    max_stem = max(1, max_len - len(ext_suffix))
    if len(clean_stem) > max_stem:
        clean_stem = clean_stem[:max_stem].rstrip(' .') or fallback[:max_stem]
        clean_stem = _neutralize_reserved_prefix(clean_stem)
        if len(clean_stem) > max_stem:
            clean_stem = clean_stem[:max_stem].rstrip(' .') or fallback[:max_stem]
            if clean_stem.split('.', 1)[0].strip().upper() in RESERVED_WINDOWS_NAMES:
                clean_stem = fallback[:max_stem]

    result = f'{clean_stem}{ext_suffix}'
    if not safe_windows_name(result) or len(result) > max_len:
        fb = f'{fallback}{ext_suffix}'
        if ext_suffix and safe_windows_name(fb) and len(fb) <= max_len:
            return fb
        return fallback
    return result


def append_windows_suffix(name: str, suffix: str, *, is_file: bool = False, max_len: int = 240) -> str:
    """Anexa ``suffix`` (ex.: ``' [origem ID]'`` ou ``' [ID]'``) preservando extensão e limite Windows."""
    clean_suffix = _replace_invalid_chars(suffix).rstrip(' .')
    trimmed_name = str(name or '').strip().rstrip(' .')
    if is_file:
        stem, dot, ext = trimmed_name.rpartition('.')
        if dot and stem and ext and len(ext) <= 15 and not any(ch in ext for ch in (' ', '/', '\\')):
            ext_part = f'.{_replace_invalid_chars(ext).strip(" .")}'
            budget = max(1, max_len - len(clean_suffix) - len(ext_part))
            trimmed = _neutralize_reserved_prefix(stem[:budget].rstrip(' .') or 'arquivo')
            if len(trimmed) > budget:
                trimmed = trimmed[:budget].rstrip(' .') or 'arquivo'
            return sanitize_windows_name(f'{trimmed}{clean_suffix}{ext_part}', is_file=True, max_len=max_len)
    budget = max(1, max_len - len(clean_suffix))
    trimmed = _neutralize_reserved_prefix(trimmed_name[:budget].rstrip(' .') or ('arquivo' if is_file else 'pasta'))
    if len(trimmed) > budget:
        trimmed = trimmed[:budget].rstrip(' .') or ('arquivo' if is_file else 'pasta')
    return sanitize_windows_name(f'{trimmed}{clean_suffix}', is_file=is_file, max_len=max_len)
