"""Normal local process: configured binding, one worker, no debug autoreload."""

import logging
import sys
from contextlib import ExitStack

import uvicorn

from app.config import load_settings
from app.logging_setup import configure_logging, event
from app.main import create_app
from app.windows_instance import windows_instance


def main():
    handlers = []
    instance_stack = ExitStack()
    try:
        settings = load_settings()
        # Acquire before logging/app lifespan: a duplicate must not rotate the
        # owner's logs or mark its active lecture jobs interrupted.
        acquired = instance_stack.enter_context(windows_instance(settings.data_root))
        if not acquired:
            if sys.stderr is not None:
                print("Recora is already running for this data root.", file=sys.stderr)
            return 0
        handlers = configure_logging(settings)
        uvicorn.run(create_app(settings), host=settings.host, port=settings.port,
                    workers=1, reload=False, access_log=False, log_config=None,
                    proxy_headers=False)
    except (ValueError, OSError) as exc:
        # No configuration values or private paths in terminal output.
        event("critical_dependency_failure", level=logging.CRITICAL,
              dependency="runtime", error_type=type(exc).__name__)
        if sys.stderr is not None:
            print("Recora could not start. Check config.local.json, storage and logs.", file=sys.stderr)
        return 1
    finally:
        try:
            for handler in handlers:
                handler.flush()
                handler.close()
        finally:
            instance_stack.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
