"""
Die Originaldatei einer Fahrt ablegen und wieder lesen. Die einzige Stelle, die weiß, dass
neue Dateien gepackt liegen: wer alte Fahrten mitbringt, bringt leicht ein paar hundert
Dateien auf einmal, und FIT, GPX und TCX werden gepackt auf ein Drittel bis ein Zwanzigstel
klein. Ältere Dateien liegen ungepackt und werden genauso gelesen.
"""

import gzip

from django.core.files.base import ContentFile

from .models import Ride


def store(ride: Ride, content: bytes, data_format: str) -> None:
    """Setzt `ride.source_file`; gespeichert wird die Fahrt vom Aufrufer."""
    # mtime=0: dieselbe Datei ergibt immer dieselben Bytes.
    packed = gzip.compress(content, mtime=0)
    ride.source_file.save(f"fahrt.{data_format}.gz", ContentFile(packed), save=False)


def read(ride: Ride) -> tuple[bytes, str]:
    """Inhalt und Format (`fit`, `gpx`, `tcx`), so wie die Datei hereinkam."""
    with ride.source_file.open("rb") as handle:
        content = handle.read()
    name = ride.source_file.name.lower()
    if name.endswith(".gz"):
        content, name = gzip.decompress(content), name.removesuffix(".gz")
    return content, name.rsplit(".", 1)[-1]
