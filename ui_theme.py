"""Readable text colors; decorative fills keep the existing glass palette."""
INK = '#22324C'
MUTED = '#52647C'
OK = '#177D70'
WARN = '#8C6314'
DANGER = '#AD3935'
BLUE_TEXT = '#315EBC'
PURPLE_TEXT = '#6650A8'
STATUS_COLORS = {'ok':OK,'warn':WARN,'danger':DANGER,'unknown':MUTED}
FOCUS_STYLE = f'''
QPushButton:focus, QToolButton:focus {{border-color:{BLUE_TEXT};}}
QPushButton#soft:focus, QPushButton#quiet:focus, QPushButton#close:focus,
QPushButton#link:focus, QPushButton#save:focus {{border-color:{BLUE_TEXT};}}
'''


def text_color(accent):
    return {'#548cf5':BLUE_TEXT,'#648ee9':BLUE_TEXT,'#20b5a6':OK,'#2eb6a7':OK,
            '#e27473':DANGER,'#7567d7':PURPLE_TEXT,'#8a79d6':PURPLE_TEXT,
            '#58a6bd':'#286B80','#687b94':MUTED}.get(accent.lower(),accent)


def health_level(remaining, limited=False):
    if limited or remaining < 20:
        return 'danger'
    if remaining < 50:
        return 'warn'
    return 'ok'


def quota_health(limits):
    if not limits.meters:
        return 'unknown','待更新',None
    remaining = min(m.remaining for m in limits.meters)
    limited = any(m.limited for m in limits.meters)
    level = health_level(remaining,limited)
    hint = '受限' if limited else {'danger':'偏低','warn':'注意','ok':'充足'}[level]
    return level,hint,remaining
