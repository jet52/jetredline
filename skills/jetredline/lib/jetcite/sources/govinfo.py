"""GovInfo URL generation: U.S. Code, Public and Private Laws, Statutes at
Large, and the Federal Register.

Every URL goes through govinfo's link service (``/link/{collection}/...``),
which GPO documents as stable and which redirects to the current package
URL. For the Statutes at Large and the Federal Register the service takes
*any* page of a volume and redirects to the document that contains it, opened
at that page (``…/STATUTE-123-Pg115.pdf#page=342``), so a citation's first
page and its pinpoint page both resolve.

Coverage, checked against the live service 2026-12-18:

* Public and Private Laws: 104th Congress (1995) onward. Earlier
  Congresses get a 400, so no URL is generated for them.
* Statutes at Large: volume 1 (1789) onward, PDF only for the older volumes.
* Federal Register: volume 1 (1936) onward as PDF; HTML only for recent
  volumes, so PDF is the one link form that covers every volume.
"""

# Public and Private Laws reach govinfo from the 104th Congress.
PLAW_FIRST_CONGRESS = 104


def usc_url(title: str, section: str) -> str:
    """Generate a govinfo.gov URL for a U.S. Code section."""
    return f"https://www.govinfo.gov/link/uscode/{title}/{section}?link-type=html"


def plaw_url(congress: int | str, number: int | str, private: bool = False,
             link_type: str = "html") -> str | None:
    """A Public (or Private) Law on govinfo; None before the 104th Congress."""
    if int(congress) < PLAW_FIRST_CONGRESS:
        return None
    kind = "private" if private else "public"
    return (f"https://www.govinfo.gov/link/plaw/{int(congress)}/{kind}/"
            f"{int(number)}?link-type={link_type}")


def statute_url(volume: int | str, page: int | str) -> str:
    """The Statutes at Large PDF holding ``page`` of ``volume``, opened there."""
    return (f"https://www.govinfo.gov/link/statute/{int(volume)}/{int(page)}"
            "?link-type=pdf")


def fr_url(volume: int | str, page: int | str) -> str:
    """The Federal Register document holding ``page`` of ``volume`` (PDF,
    opened at that page)."""
    return f"https://www.govinfo.gov/link/fr/{int(volume)}/{int(page)}?link-type=pdf"
