"""Вспомогательные чистые функции для поиска дубликатов."""


def pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def plural_folders(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "папка"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "папки"
    return "папок"


def plural_files(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "файл"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "файла"
    return "файлов"