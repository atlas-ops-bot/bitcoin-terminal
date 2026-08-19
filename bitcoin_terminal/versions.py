"""
Bitcoin implementation version checker.

Fetches the latest releases for supported Bitcoin implementations from
GitHub, caches them to disk, and compares against the running node's
subversion string. Powers the Versions screen and the "Latest" line on
the Node card.

Design notes:
  * GitHub anonymous API is rate-limited to 60 req/hr. Cache aggressively
    (6h TTL by default) and only refresh on demand.
  * All network IO happens in worker threads via urllib.request — no
    external dependencies. On failure we serve whatever is cached.
  * Version comparison uses tuples of ints from a normalized version
    string. Pre-release tags (rc, beta) sort below their release.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CACHE_TTL_SECONDS = 6 * 3600  # 6 hours
_CACHE_FILE = Path(__file__).parent / '.version_cache.json'
_USER_AGENT = 'BitcoinTerminal/0.1 (+github.com/CRTao/bitcoin-terminal)'
_HTTP_TIMEOUT = 8

# Implementations we know how to look up.  The order here is the display
# order on the Versions screen.
IMPLEMENTATIONS: Dict[str, Dict[str, str]] = {
    'core': {
        'name': 'Bitcoin Core',
        'icon': '₿',
        'repo': 'bitcoin/bitcoin',
        'homepage': 'https://bitcoincore.org/en/download/',
    },
    'knots': {
        'name': 'Bitcoin Knots',
        'icon': '\U0001FAA2',
        'repo': 'bitcoinknots/bitcoin',
        'homepage': 'https://bitcoinknots.org/',
    },
    'btcd': {
        'name': 'btcd',
        'icon': '⚙',
        'repo': 'btcsuite/btcd',
        'homepage': 'https://github.com/btcsuite/btcd/releases',
    },
    'bcoin': {
        'name': 'bcoin',
        'icon': '◉',
        'repo': 'bcoin-org/bcoin',
        'homepage': 'https://github.com/bcoin-org/bcoin/releases',
    },
    'libbitcoin': {
        'name': 'Libbitcoin',
        'icon': '▣',
        'repo': 'libbitcoin/libbitcoin-system',
        'homepage': 'https://github.com/libbitcoin/libbitcoin-system/releases',
    },
}


# ── Subversion parsing ────────────────────────────────────────────────

_KNOTS_SIG = re.compile(r'knots', re.IGNORECASE)
_VER_IN_SUBVER = re.compile(r':(\d+\.\d+(?:\.\d+)*)')


def detect_impl_id(subversion: str) -> str:
    """Return the implementation id for a getnetworkinfo subversion.

    Knots reports itself as `/Satoshi:26.0.0.knots20240816/`, so we
    check for the 'knots' marker before falling back to Core.
    """
    sv = subversion or ''
    if _KNOTS_SIG.search(sv):
        return 'knots'
    if '/Satoshi:' in sv:
        return 'core'
    if '/btcd:' in sv.lower():
        return 'btcd'
    if '/bcoin' in sv.lower():
        return 'bcoin'
    if '/libbitcoin' in sv.lower():
        return 'libbitcoin'
    return 'unknown'


def parse_version_from_subversion(subversion: str) -> str:
    """Extract the version string from a subversion (e.g. '27.0.0')."""
    m = _VER_IN_SUBVER.search(subversion or '')
    return m.group(1) if m else ''


_NUM_RE = re.compile(r'\d+')


def version_tuple(version: str) -> Tuple[int, ...]:
    """Turn '27.1' / 'v27.1.0-rc1' / '0.21.1' into a sortable tuple.

    Pre-release suffixes (rc, beta, alpha) are folded in as a negative
    ordinal so 27.0.0rc1 < 27.0.0.
    """
    if not version:
        return ()
    v = version.strip().lower().lstrip('v')
    # Split on the first pre-release marker
    core, pre = v, ''
    for marker in ('rc', 'beta', 'alpha', '-rc', '-beta', '-alpha'):
        idx = v.find(marker)
        if idx > 0:
            core = v[:idx].rstrip('.-')
            pre = v[idx:]
            break

    parts = [int(m.group(0)) for m in _NUM_RE.finditer(core)]
    if not parts:
        return ()

    if pre:
        pre_nums = [int(m.group(0)) for m in _NUM_RE.finditer(pre)]
        pre_ord = pre_nums[0] if pre_nums else 0
        # Sort as (…, -1, pre_ord) so 27.0.0rc1 < 27.0.0 < 27.0.1
        return tuple(parts) + (-1, pre_ord)
    # Full release sorts above any pre-release of the same base
    return tuple(parts) + (0,)


# ── GitHub API ────────────────────────────────────────────────────────

def _fetch_json(url: str, timeout: int = _HTTP_TIMEOUT) -> Optional[Any]:
    """GET a URL, return decoded JSON, or None on any error."""
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': _USER_AGENT,
            'Accept': 'application/vnd.github+json',
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError):
        return None


def _github_releases(repo: str, per_page: int = 20) -> List[Dict[str, Any]]:
    """Fetch releases for an owner/repo. Returns [] on failure."""
    url = (f'https://api.github.com/repos/{repo}/releases'
           f'?per_page={per_page}')
    data = _fetch_json(url)
    if not isinstance(data, list):
        return []
    releases: List[Dict[str, Any]] = []
    for r in data:
        tag = r.get('tag_name') or ''
        if not tag:
            continue
        # Ignore drafts; keep prereleases (some projects publish rc's)
        if r.get('draft'):
            continue
        releases.append({
            'tag': tag,
            'name': r.get('name') or tag,
            'version': _clean_version(tag),
            'published_at': r.get('published_at') or '',
            'prerelease': bool(r.get('prerelease')),
            'html_url': r.get('html_url') or '',
            'body': r.get('body') or '',
        })
    releases.sort(key=lambda r: version_tuple(r['version']), reverse=True)
    return releases


_TAG_STRIP = re.compile(r'^(v|version[-_]?)', re.IGNORECASE)


def _clean_version(tag: str) -> str:
    """Strip common tag prefixes so '27.0.0' comes out of 'v27.0.0'."""
    return _TAG_STRIP.sub('', tag).strip()


# ── Disk cache ────────────────────────────────────────────────────────

def _load_cache() -> Dict[str, Any]:
    try:
        if _CACHE_FILE.exists():
            return json.loads(_CACHE_FILE.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_cache(cache: Dict[str, Any]) -> None:
    try:
        _CACHE_FILE.write_text(json.dumps(cache), encoding='utf-8')
    except OSError:
        pass


class VersionChecker:
    """Coordinates cached lookups of implementation releases.

    Not thread-safe against concurrent refresh() calls to the same
    impl_id, but the TUI only kicks refreshes from a single worker.
    """

    def __init__(self, cache_ttl: int = CACHE_TTL_SECONDS):
        self._cache_ttl = cache_ttl
        self._cache: Dict[str, Any] = _load_cache()

    # ── Cache access ─────────────────────────────────────────────

    def cached_releases(self, impl_id: str) -> List[Dict[str, Any]]:
        entry = self._cache.get(impl_id) or {}
        return entry.get('releases') or []

    def cache_age(self, impl_id: str) -> Optional[float]:
        entry = self._cache.get(impl_id) or {}
        ts = entry.get('ts')
        if not ts:
            return None
        return max(0.0, time.time() - ts)

    def is_fresh(self, impl_id: str) -> bool:
        age = self.cache_age(impl_id)
        return age is not None and age < self._cache_ttl

    # ── Fetching ─────────────────────────────────────────────────

    def refresh(self, impl_id: str, force: bool = False) -> bool:
        """Re-fetch releases for one implementation. Returns True on
        network success (cache updated), False if we kept the old data.
        """
        if impl_id not in IMPLEMENTATIONS:
            return False
        if not force and self.is_fresh(impl_id):
            return True
        repo = IMPLEMENTATIONS[impl_id]['repo']
        releases = _github_releases(repo)
        if not releases:
            return False
        self._cache[impl_id] = {
            'ts': time.time(),
            'releases': releases,
        }
        _save_cache(self._cache)
        return True

    def refresh_all(self, force: bool = False) -> Dict[str, bool]:
        return {imp: self.refresh(imp, force=force)
                for imp in IMPLEMENTATIONS}

    # ── Queries ──────────────────────────────────────────────────

    def latest_release(self, impl_id: str,
                       include_prerelease: bool = False
                       ) -> Optional[Dict[str, Any]]:
        for rel in self.cached_releases(impl_id):
            if rel.get('prerelease') and not include_prerelease:
                continue
            return rel
        return None

    def find_release_for(self, impl_id: str,
                         version: str) -> Optional[Dict[str, Any]]:
        """Find the release entry whose version matches (best-effort)."""
        if not version:
            return None
        target = version_tuple(version)
        for rel in self.cached_releases(impl_id):
            if version_tuple(rel['version']) == target:
                return rel
        # Fallback: prefix match (handles 'knots20240816' style suffixes)
        for rel in self.cached_releases(impl_id):
            if rel['version'].startswith(version) or \
                    version.startswith(rel['version']):
                return rel
        return None

    def compare(self, subversion: str) -> Dict[str, Any]:
        """Compare a running node's subversion to the cached latest.

        Returns a dict with:
          impl_id, impl_name, impl_icon, current_version,
          current_release (dict|None), latest_release (dict|None),
          update_available (bool), missed_releases (list[dict])
        """
        impl_id = detect_impl_id(subversion)
        current_version = parse_version_from_subversion(subversion)
        info = IMPLEMENTATIONS.get(impl_id, {
            'name': 'Unknown', 'icon': '?', 'repo': '', 'homepage': '',
        })
        current = self.find_release_for(impl_id, current_version) \
            if impl_id in IMPLEMENTATIONS else None
        latest = self.latest_release(impl_id) \
            if impl_id in IMPLEMENTATIONS else None

        update_available = False
        missed: List[Dict[str, Any]] = []
        if latest and current_version:
            latest_tup = version_tuple(latest['version'])
            current_tup = version_tuple(current_version)
            update_available = latest_tup > current_tup
            if update_available:
                # Releases strictly newer than what we're running
                for rel in self.cached_releases(impl_id):
                    if rel.get('prerelease'):
                        continue
                    if version_tuple(rel['version']) > current_tup:
                        missed.append(rel)

        return {
            'impl_id': impl_id,
            'impl_name': info.get('name', impl_id),
            'impl_icon': info.get('icon', ''),
            'homepage': info.get('homepage', ''),
            'current_version': current_version,
            'current_release': current,
            'latest_release': latest,
            'update_available': update_available,
            'missed_releases': missed,
        }


# ── Update helpers ────────────────────────────────────────────────────

def detect_install_method(binary_path: Optional[str] = None) -> Dict[str, Any]:
    """Detect how bitcoind was installed, so we know how to upgrade.

    Returns:
      {'method': 'homebrew'|'apt'|'manual'|'unknown', 'command': str|None,
       'binary': str|None, 'notes': str}
    """
    binary = binary_path or shutil.which('bitcoind') \
        or shutil.which('bitcoin-qt')
    info: Dict[str, Any] = {
        'method': 'unknown',
        'command': None,
        'binary': binary,
        'notes': '',
    }
    if not binary:
        info['notes'] = 'No bitcoind found in PATH.'
        return info

    lower = binary.lower()
    # Homebrew
    if '/homebrew/' in lower or '/usr/local/cellar/' in lower:
        info['method'] = 'homebrew'
        info['command'] = 'brew upgrade bitcoin'
        info['notes'] = 'Detected Homebrew install.'
        return info
    # Bitcoin-Qt app bundle on macOS
    if '.app/contents/' in lower:
        info['method'] = 'macos-app'
        info['command'] = None
        info['notes'] = ('macOS .app bundle. Download the new dmg from '
                         'bitcoincore.org and replace.')
        return info
    # Snap
    if '/snap/' in lower:
        info['method'] = 'snap'
        info['command'] = 'sudo snap refresh bitcoin-core'
        info['notes'] = 'Detected snap install.'
        return info
    # apt / system paths
    if lower.startswith('/usr/bin/') or lower.startswith('/usr/local/bin/'):
        # Best-effort: check dpkg
        try:
            r = subprocess.run(['dpkg', '-S', binary],
                               capture_output=True, timeout=2, text=True)
            if r.returncode == 0 and r.stdout:
                info['method'] = 'apt'
                info['command'] = ('sudo apt update && '
                                   'sudo apt install --only-upgrade bitcoind')
                info['notes'] = 'Detected apt (dpkg) install.'
                return info
        except (OSError, subprocess.SubprocessError):
            pass
        info['method'] = 'manual'
        info['notes'] = ('Binary in a system path but no package manager '
                         'was detected. Replace manually.')
        return info

    info['method'] = 'manual'
    info['notes'] = ('Manual install. Download from bitcoincore.org and '
                     'replace the binary.')
    return info


def can_auto_update(method: str) -> bool:
    """Only Homebrew is safe enough to auto-run today."""
    return method == 'homebrew'


def find_bitcoind_binary() -> Optional[str]:
    """Return the resolved path of an installed bitcoind, or None."""
    for candidate in ('bitcoind',
                      '/opt/homebrew/bin/bitcoind',
                      '/usr/local/bin/bitcoind',
                      '/usr/bin/bitcoind',
                      '/snap/bitcoin-core/current/bin/bitcoind'):
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        if candidate.startswith('/') and Path(candidate).is_file():
            return candidate
    return None


def format_published_date(iso: str) -> str:
    """'2024-11-06T22:00:00Z' → '2024-11-06'. Fallback to the raw string."""
    if not iso:
        return ''
    return iso.split('T', 1)[0] if 'T' in iso else iso
