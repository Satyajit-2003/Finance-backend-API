"""Preview recent Gmail transactions without saving them."""

import argparse
import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.auth.transport.requests import AuthorizedSession

from .config.settings import ConfigError, load_settings
from .filter.prefilter import Prefilter
from .gmail.client import GmailClient, GmailError, oauth_credentials
from .parser.extractors import TransactionExtractor
from .pipeline.report import DebitReport
from .pipeline.runner import run

LOGGER = logging.getLogger("gmail_forwarder")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Count matches without saving them (the default).")
    mode.add_argument("--check-config", action="store_true", help="Validate settings and templates locally.")
    parser.add_argument("--report", action="store_true", help="Print a masked debit table.")
    parser.add_argument("--timezone", default="UTC", help="IANA time zone for received times in the report.")
    options = parser.parse_args()
    if options.report and options.check_config:
        parser.error("--report cannot be used with --check-config")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    LOGGER.setLevel(logging.INFO)
    try:
        settings = load_settings()
        extractor = TransactionExtractor(settings.parser)
        if options.check_config:
            LOGGER.info("Config and parser rules are valid.")
            return 0
        report = DebitReport(ZoneInfo(options.timezone), settings.parser.default_currency) if options.report else None
        with AuthorizedSession(oauth_credentials(settings.oauth), refresh_timeout=15) as session:
            session.trust_env = False
            counts = run(
                GmailClient(session, settings.gmail), Prefilter(settings.filter), extractor,
                report=report.add if report is not None else None,
            )
        if report is not None:
            print(report.markdown())
        return int(bool(counts.invalid_payload))
    except ZoneInfoNotFoundError:
        LOGGER.error("Unknown report time zone. Use an IANA name such as Asia/Kolkata.")
    except (ConfigError, GmailError) as error:
        LOGGER.error("%s", error)
    except Exception:
        LOGGER.error("The Gmail preview failed.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
