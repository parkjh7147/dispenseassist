import logging
import sys
import threading
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path


def setup_logging(base_dir: Path):
    log_dir = Path(base_dir) / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / 'dispense_assist.log'
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, TimedRotatingFileHandler) for h in root.handlers):
        h = TimedRotatingFileHandler(log_path, when='midnight', backupCount=14, encoding='utf-8')
        h.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s'))
        root.addHandler(h)
    def _hook(exc_type, exc, tb):
        logging.getLogger('unhandled').exception('처리되지 않은 예외', exc_info=(exc_type, exc, tb))
    sys.excepthook = _hook
    try:
        threading.excepthook = lambda args: logging.getLogger('thread').exception(
            '스레드 예외: %s', args.thread.name if args.thread else '', exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    except Exception:
        pass
    return log_path
