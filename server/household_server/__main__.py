import logging
import os
import ssl

from aiohttp import web

from .api import Api
from .settings import Settings


def main() -> None:
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_environment()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(settings.secrets / "tls_cert", settings.secrets / "tls_key")
    # In the log only method, path, result and duration: never headers nor contents.
    web.run_app(Api(settings).app(), port=settings.port, ssl_context=tls, print=None, shutdown_timeout=5,
                access_log_format='%a "%r" %s %b %Tf')


if __name__ == "__main__":
    main()
