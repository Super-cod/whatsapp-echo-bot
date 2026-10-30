"""Ad / tracker request filter for the agent's browser.

Requests to known ad and tracking domains are dropped before they load. That keeps page
snapshots about the actual page (ads otherwise fill the element list and the text the model
reads), avoids "element is covered" click failures from overlays, and makes pages settle
faster. It works in every browser mode because it runs in our code, not in the browser.

It does not touch captchas or bot checks.

Built-in list below; BROWSER_BLOCKLIST can point to a bigger hosts file (e.g. StevenBlack),
and BROWSER_ADBLOCK_ALLOW lists sites that break with blocking (no filtering on those pages).
"""
import logging
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger(__name__)

# Major ad networks, ad exchanges and trackers. Matching includes subdomains.
BUILTIN = """
doubleclick.net googlesyndication.com googleadservices.com adservice.google.com googletagservices.com
google-analytics.com googletagmanager.com pagead2.googlesyndication.com
amazon-adsystem.com adsystem.amazon.com
taboola.com outbrain.com outbrainimg.com revcontent.com mgid.com zergnet.com
criteo.com criteo.net adnxs.com adsrvr.org rubiconproject.com pubmatic.com openx.net casalemedia.com indexww.com
contextweb.com bidswitch.net 3lift.com triplelift.com sharethrough.com yieldmo.com teads.tv smartadserver.com
adform.net media.net quantserve.com quantcount.com scorecardresearch.com moatads.com doubleverify.com
adsafeprotected.com serving-sys.com sizmek.com spotxchange.com springserve.com lijit.com sovrn.com
zedo.com popads.net propellerads.com popcash.net adcash.com exoclick.com juicyads.com trafficjunky.net
hotjar.com mouseflow.com crazyegg.com fullstory.com clarity.ms
connect.facebook.net ads.linkedin.com ads.twitter.com analytics.twitter.com ads-twitter.com
static.ads-twitter.com bat.bing.com ads.yahoo.com advertising.com adtech.de
branch.io app-measurement.com adjust.com appsflyer.com
izooto.com onesignal.com pushcrew.com vdo.ai colombiaonline.com ctnsnet.com
chartbeat.com chartbeat.net parsely.com addthis.com addtoany.com sharethis.com bidcliq.com moengage.com
stats.wp.com pixel.wp.com newrelic.com nr-data.net segment.io segment.com mixpanel.com amplitude.com
"""


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().rstrip(".")


class AdFilter:
    def __init__(self, hosts_file: str | Path | None = None, allow_sites=(), builtin: bool = True):
        self.blocked: set[str] = set(BUILTIN.split()) if builtin else set()
        if hosts_file:
            self.load_hosts(hosts_file)
        self.allow_sites = {s.strip().lower().removeprefix("www.") for s in allow_sites if s.strip()}

    def load_hosts(self, path: str | Path):
        """Read a hosts-format blocklist ('0.0.0.0 ads.example.com') or a plain one-domain-per-line list."""
        p = Path(path)
        if not p.exists():
            log.warning("Browser blocklist %s not found; using the built-in list only", p)
            return
        added = 0
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            domain = parts[1] if len(parts) >= 2 and parts[0] in ("0.0.0.0", "127.0.0.1", "::") else parts[0]
            domain = domain.lower().strip(".")
            if "." in domain and domain not in ("localhost", "local", "0.0.0.0"):
                self.blocked.add(domain)
                added += 1
        log.info("Loaded %d blocked domains from %s", added, p)

    def allowed_page(self, page_url: str) -> bool:
        host = _host(page_url)
        return any(host == s or host.endswith("." + s) for s in self.allow_sites)

    def is_blocked(self, url: str, page_url: str = "") -> bool:
        if not url.startswith(("http://", "https://")):
            return False
        if page_url and self.allowed_page(page_url):
            return False
        host = _host(url)
        if not host:
            return False
        page_host = _host(page_url)
        parts = host.split(".")
        for i in range(len(parts) - 1):
            domain = ".".join(parts[i:])
            if domain in self.blocked:
                # Never block the site the user actually opened (e.g. visiting taboola.com itself).
                return not (page_host == domain or page_host.endswith("." + domain))
        return False
