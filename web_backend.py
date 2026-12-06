"""WebView2 collector process entry point and shared model display helper."""
import re
from model_identity import model_name, model_key


def plain(value):
    return re.sub(r'<[^>]*>', '', str(value))


def display_models(rows):
    return [{'name': model_name(name), 'key': model_key(name), 'original_name': name,
             'source': source, 'tokens': amount} for name, source, amount in rows]


def main(handle, parent_pid, preview=False):
    """Run the pure-Python headless collector backend (zero PySide6 dependency)."""
    from headless_backend import main as headless_main
    headless_main(handle, parent_pid, preview)
